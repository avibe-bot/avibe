// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { createInstance } from 'i18next';
import { I18nextProvider } from 'react-i18next';
import { desktopEn as en, desktopZh as zh } from '../i18n/desktop';
import { AccountApp } from './AccountApp';
import type { DesktopClientState, InstanceSwitch } from './bridge';

const send = vi.hoisted(() => vi.fn(async () => null));
const update = vi.hoisted(() => ({ value: {} as Record<string, unknown> }));
const bridge = vi.hoisted(() => ({ failed: false, error: null as string | null }));
// What the shell reports for the selected instance; absent from a shell that predates it.
const shown = vi.hoisted(() => ({
  instance: undefined as unknown,
  switching: undefined as InstanceSwitch | undefined,
  stateOverride: null as Partial<DesktopClientState> | null,
}));
vi.mock('./useAccountClient', () => ({
  useAccountClient: () => bridge.failed ? { error: 'bridge_unavailable', send, state: null } : ({
    error: bridge.error,
    send,
    state: {
      version: 1, revision: 1, generation: 4,
      account: { status: 'signed_in', identity: { id: 'fixture', email: 'max@example.test' }, email: null, gate: null, methods: [] },
      connection: { status: 'remote_connected', committed: { kind: 'remote', name: 'Studio', instance_id: 'studio', canonical_origin: 'https://studio.example' }, pending: null },
      enrollment: { status: 'failed', instance_id: null, error_code: 'persistence_failed' },
      catalog: { status: 'idle', instances: [] },
      local: { name: '小麦的 Mac', remote_access: 'off' },
      desktop: {
        version: '3.2.6',
        update: { phase: 'available', latest: '3.2.7', channel: 'stable', prereleases: false, autoUpdate: false, hostActions: ['check', 'prereleases', 'auto_update'], skippedVersion: null, interactive: true, ...update.value },
      },
      consent: null,
      remote_auxiliary: 'disabled_incomplete',
      ...(shown.instance === undefined ? {} : { instance_update: shown.instance }),
      instance_switch: shown.switching,
      ...shown.stateOverride,
    },
  }),
}));
afterEach(() => { cleanup(); vi.clearAllMocks(); vi.unstubAllGlobals(); update.value = {}; bridge.failed = false; bridge.error = null; shown.instance = undefined; shown.switching = undefined; shown.stateOverride = null; window.history.replaceState(null, '', '/'); });

// ui/design: update/panel/trusted-view
it('AUTH-SETUP-178 the trusted update view acts on this computer\'s desktop app with the same panel', async () => {
  window.history.replaceState(null, '', '/account/index.html?view=updates');
  const i18n = createInstance(); await i18n.init({ lng: 'en', resources: { en: { translation: en } } });
  render(<I18nextProvider i18n={i18n}><AccountApp /></I18nextProvider>);
  expect(screen.getByText(en.update.trustedView.title)).toBeTruthy();
  expect(screen.getByText(en.update.status.available)).toBeTruthy();
  expect(screen.queryByText(en.desktopAccount.errors.request)).toBeNull();
  fireEvent.click(screen.getByRole('button', { name: en.update.action.update }));
  expect(send).toHaveBeenCalledWith({ type: 'update_install', target_version: '3.2.7' });
});

it('AUTH-SETUP-178 the trusted update view keeps an accepted install failure distinct from a failed check', async () => {
  window.history.replaceState(null, '', '/account/index.html?view=updates');
  send.mockResolvedValue({ ok: true, state: { generation: 4 } } as never);
  const i18n = createInstance(); await i18n.init({ lng: 'en', resources: { en: { translation: en } } });
  const rendered = render(<I18nextProvider i18n={i18n}><AccountApp /></I18nextProvider>);
  fireEvent.click(screen.getByRole('button', { name: en.update.action.update }));
  await waitFor(() => expect(send).toHaveBeenCalledWith({ type: 'update_install', target_version: '3.2.7' }));
  update.value = { phase: 'error', latest: null };
  await act(async () => { rendered.rerender(<I18nextProvider i18n={i18n}><AccountApp /></I18nextProvider>); });
  expect(await screen.findByText(en.update.failure.install.title)).toBeTruthy();
  expect(screen.queryByText(en.update.status.checkFailed)).toBeNull();
});

it('AUTH-SETUP-178 a rejected trusted install does not turn a later check error into install failure', async () => {
  window.history.replaceState(null, '', '/account/index.html?view=updates');
  send.mockResolvedValue(null);
  const i18n = createInstance(); await i18n.init({ lng: 'en', resources: { en: { translation: en } } });
  const rendered = render(<I18nextProvider i18n={i18n}><AccountApp /></I18nextProvider>);
  fireEvent.click(screen.getByRole('button', { name: en.update.action.update }));
  await waitFor(() => expect(send).toHaveBeenCalledWith({ type: 'update_install', target_version: '3.2.7' }));
  update.value = { phase: 'error', latest: null };
  await act(async () => { rendered.rerender(<I18nextProvider i18n={i18n}><AccountApp /></I18nextProvider>); });
  expect(await screen.findByText(en.update.status.checkFailed)).toBeTruthy();
  expect(screen.queryByText(en.update.failure.install.title)).toBeNull();
});

// ui/design: chrome/remote-update-popup. While the main window shows another computer, the
// shell opens this page in its own popup window: the same panel, closed by Escape or a click
// outside it, never sending an account action (the shell refuses those from this window).
it('AUTH-SETUP-178 the update popup is the same panel, closed by Escape or a click outside', async () => {
  window.history.replaceState(null, '', '/account/index.html?view=update-popover');
  const invoke = vi.fn(async () => undefined);
  vi.stubGlobal('__TAURI_INTERNALS__', { invoke });
  const i18n = createInstance(); await i18n.init({ lng: 'en', resources: { en: { translation: en } } });
  render(<I18nextProvider i18n={i18n}><AccountApp /></I18nextProvider>);
  const dialog = screen.getByRole('dialog', { name: en.dashboard.versionAndUpdate });
  expect(screen.queryByText(en.update.trustedView.title)).toBeNull();
  fireEvent.click(screen.getByRole('button', { name: en.update.action.update }));
  expect(send).toHaveBeenCalledWith({ type: 'update_install', target_version: '3.2.7' });
  fireEvent.click(dialog);
  expect(invoke).not.toHaveBeenCalled();
  fireEvent.keyDown(window, { key: 'Escape' });
  expect(invoke).toHaveBeenCalledWith('plugin:window|close', { label: 'update-popover' });
  invoke.mockClear();
  fireEvent.click(document.querySelector('[data-update-popover]')!);
  expect(invoke).toHaveBeenCalledWith('plugin:window|close', { label: 'update-popover' });
  expect(send).not.toHaveBeenCalledWith({ type: 'cancel' });
});

it('AUTH-SETUP-178 the update popup still shows why it cannot reach the desktop app', () => {
  window.history.replaceState(null, '', '/account/index.html?view=update-popover');
  bridge.failed = true;
  render(<AccountApp />);
  expect(screen.getByRole('dialog', { name: 'dashboard.versionAndUpdate' })).toBeTruthy();
  expect(screen.getByText('desktopAccount.errors.bridge')).toBeTruthy();
});

// The remote note lives in the instance menu only, where switching happens; full pages do not repeat it.
it('AUTH-SETUP-179 full pages do not repeat the remote-instance note', async () => {
  window.history.replaceState(null, '', '/account/index.html?view=instances');
  const i18n = createInstance(); await i18n.init({ lng: 'en', resources: { en: { translation: en } } });
  render(<I18nextProvider i18n={i18n}><AccountApp /></I18nextProvider>);
  expect(screen.queryByText(en.desktopClient.auxiliaryIncomplete)).toBeNull();
});

it('keeps the switch announcement outside busy regions while the native request is pending', async () => {
  window.history.replaceState(null, '', '/account/index.html?view=instances');
  shown.switching = { instance_id: 'other', name: 'Other', phase: 'loading_workbench', slow: true, retryable: true, error_code: null };
  let finish!: (value: null) => void;
  send.mockImplementationOnce(() => new Promise<null>((resolve) => { finish = resolve; }));
  const i18n = createInstance(); await i18n.init({ lng: 'en', resources: { en: { translation: en } } });
  render(<I18nextProvider i18n={i18n}><AccountApp /></I18nextProvider>);
  fireEvent.click(screen.getByRole('button', { name: en.common.retry }));
  expect(send).toHaveBeenCalledWith({ type: 'retry_instance_switch' });
  expect(screen.getByRole('status').closest('[aria-busy="true"]')).toBeNull();
  expect(document.querySelector('[data-instance-list]')?.getAttribute('aria-busy')).toBe('true');
  await act(async () => { finish(null); });
});

// ui/design: update/instance-and-app. The owner clicked Update here meaning the instance he was looking at,
// and the app on this computer was updated instead: the panel had one "Update" and no owner on it.
const instanceReady = (extra: Record<string, unknown> = {}) => ({
  instance_id: 'studio', status: 'ready', can_manage: true, request: null, fetched_at: '2026-11-20T07:00:00Z',
  snapshot: { current: '3.2.5', latest: '3.2.7', has_update: true, error: null, prereleases: false, auto_update: false },
  ...extra,
});
async function openPopup() {
  window.history.replaceState(null, '', '/account/index.html?view=update-popover');
  send.mockResolvedValue({ ok: true, state: { generation: 4 } } as never);
  const i18n = createInstance(); await i18n.init({ lng: 'en', resources: { en: { translation: en } } });
  render(<I18nextProvider i18n={i18n}><AccountApp /></I18nextProvider>);
  const section = (kind: string) => document.querySelector<HTMLElement>(`[data-update-subject="${kind}"]`);
  return { instance: section('instance'), app: section('app') };
}

it("the popup on another computer's instance updates the instance from its own section, and the app from its own", async () => {
  shown.instance = instanceReady();
  const { instance, app } = await openPopup();
  // The instance first, by its name and with its own version; then this computer's app with its own.
  expect(instance!.textContent).toContain('Studio');
  expect(instance!.textContent).toContain('3.2.5');
  expect(app!.textContent).toContain(en.update.subject.app);
  expect(app!.textContent).toContain('3.2.6');
  expect(screen.queryByRole('button', { name: en.update.action.update })).toBeNull();

  fireEvent.click(screen.getByRole('button', { name: 'Update Studio' }));
  // Exactly the version on screen, to the instance; nothing to this computer's updater.
  await waitFor(() => expect(send).toHaveBeenCalledExactlyOnceWith({ type: 'instance_update_install', target_version: '3.2.7' }));
  fireEvent.click(await screen.findByRole('button', { name: 'Update this app' }));
  await waitFor(() => expect(send).toHaveBeenLastCalledWith({ type: 'update_install', target_version: '3.2.7' }));
  expect(send).toHaveBeenCalledTimes(2);
});

it('one check in the popup asks both updaters', async () => {
  shown.instance = instanceReady();
  await openPopup();
  fireEvent.click(screen.getByRole('button', { name: en.update.action.check }));
  await waitFor(() => expect(send.mock.calls.map(([action]) => (action as { type: string }).type)).toEqual(['update_check', 'instance_update_check']));
});

it("a member's check reads the instance again instead of asking for a check the shell would refuse", async () => {
  shown.instance = instanceReady({ can_manage: false });
  await openPopup();
  fireEvent.click(screen.getByRole('button', { name: en.update.action.check }));
  await waitFor(() => expect(send.mock.calls.map(([action]) => (action as { type: string }).type)).toEqual(['update_check', 'instance_update_refresh']));
});

it("a failed install of the instance is told by its section, not also by this page's connection notice", async () => {
  // The shell's receipt says the install failed; the client reports the same refusal as an error code.
  shown.instance = instanceReady({ request: { action: 'install', phase: 'failed', target: '3.2.7', error_code: 'install_failed', updated_at: new Date(Date.now() + 60_000).toISOString(), following: false, installed_from: '3.2.5' } });
  bridge.error = 'install_failed';
  const { instance } = await openPopup();
  expect(instance!.textContent).toContain(en.update.failure.install.title);
  fireEvent.click(screen.getByRole('button', { name: en.update.action.retry }));
  await waitFor(() => expect(send).toHaveBeenCalledWith({ type: 'instance_update_install', target_version: '3.2.7' }));
  expect(screen.queryByText(en.desktopAccount.errors.request)).toBeNull();
});

const accepted = (following: boolean) => ({ action: 'install', phase: 'accepted', target: '3.2.7', error_code: null, updated_at: '2026-11-20T07:03:17Z', following, installed_from: '3.2.5' });

it('while the shell follows an accepted install, the instance section offers nothing the shell would refuse', async () => {
  shown.instance = instanceReady({ request: accepted(true) });
  const { instance } = await openPopup();
  expect(instance!.textContent).toContain(en.update.status.restarting);
  expect(instance!.querySelector('button:not([aria-expanded])')).toBeNull();
  expect((screen.getByRole('button', { name: en.update.action.check }) as HTMLButtonElement).disabled).toBe(true);
});

it.each(['installing', 'restarting'] as const)('a host-started %s install on a desktop-managed instance makes only that section busy; this computer\'s app stays independent', async (phase) => {
  shown.instance = instanceReady({
    snapshot: {
      current: '3.2.5', latest: '3.2.7', has_update: true, error: null,
      managed_by: 'desktop', phase: 'available', desktop_version: '3.2.5',
      prereleases: false, auto_update: false, checked_at: '2026-11-20T07:00:00Z',
      host_actions: ['check', 'prereleases', 'auto_update', 'install'],
      remote_request: {
        request_id: 'old-1', target: '3.2.7', phase: 'failed', progress: null,
        error_code: 'install_failed', updated_at: '2026-11-20T07:01:00Z',
      },
      install: { phase, target: '3.2.7', started_at: '2026-11-20T07:03:17Z' },
    },
  });
  const { instance, app } = await openPopup();
  expect(instance!.textContent).toContain(phase === 'restarting' ? en.update.status.restartingHost : en.update.status.installing);
  expect(instance!.querySelector('button:not([aria-expanded])')).toBeNull();
  expect(screen.queryByRole('button', { name: 'Update Studio' })).toBeNull();
  // This computer's app section remains independent and actionable.
  expect(app!.textContent).toContain(en.update.status.available);
  const updateApp = screen.getByRole('button', { name: 'Update this app' }) as HTMLButtonElement;
  expect(updateApp.disabled).toBe(false);
  fireEvent.click(updateApp);
  await waitFor(() => expect(send).toHaveBeenCalledExactlyOnceWith({ type: 'update_install', target_version: '3.2.7' }));
});

it('once the shell has stopped following an install that changed nothing, the retry is offered and sent', async () => {
  // The instance still runs the version it had when the install was accepted.
  shown.instance = instanceReady({ request: accepted(false) });
  const { instance } = await openPopup();
  expect(instance!.textContent).toContain(en.update.failure.install.title);
  fireEvent.click(screen.getByRole('button', { name: en.update.action.retry }));
  await waitFor(() => expect(send).toHaveBeenCalledExactlyOnceWith({ type: 'instance_update_install', target_version: '3.2.7' }));
});

it('tells why an update pressed for another computer failed, in the words that computer itself uses', async () => {
  shown.instance = instanceReady({ request: { action: 'install', phase: 'failed', target: '3.2.7', error_code: 'install_failed', updated_at: '2026-11-20T07:03:17Z', following: false, installed_from: '3.2.5', install_failure: 'process_limit' } });
  const { instance } = await openPopup();
  expect(instance!.textContent).toContain('Too many programs are running to update');
  expect(instance!.textContent).toContain("This computer limits how many programs can run at once, and the limit is reached, so the update can't start. Close some you don't need, such as browsers left in the background, then select “Update” again.");
  expect(instance!.textContent).not.toContain(en.update.failure.install.title);
});

it("a refusal that leaves no receipt keeps this page's notice: the section has nothing to tell", async () => {
  // An older failed install is still the shell's last receipt; this click is refused before any new one.
  shown.instance = instanceReady({ request: { action: 'install', phase: 'failed', target: '3.2.7', error_code: 'install_failed', updated_at: '2026-11-20T07:03:17Z', following: false, installed_from: '3.2.5' } });
  bridge.error = 'busy';
  await openPopup();
  fireEvent.click(screen.getByRole('button', { name: en.update.action.retry }));
  await waitFor(() => expect(send).toHaveBeenCalledWith({ type: 'instance_update_install', target_version: '3.2.7' }));
  expect(screen.getByText(en.desktopAccount.errors.request)).toBeTruthy();
});

it("a failed check or switch on the instance, which no section tells, keeps this page's notice", async () => {
  shown.instance = instanceReady({ request: { action: 'prereleases', phase: 'failed', target: null, error_code: 'request_failed', updated_at: '2026-11-20T07:03:17Z', following: false, installed_from: null } });
  bridge.error = 'request_failed';
  await openPopup();
  fireEvent.click(screen.getByRole('button', { name: 'Studio' }));
  fireEvent.click(screen.getByRole('switch', { name: en.update.setting.prereleases }));
  await waitFor(() => expect(send).toHaveBeenCalledWith({ type: 'instance_update_set_prereleases', enabled: true }));
  expect(screen.getByText(en.desktopAccount.errors.request)).toBeTruthy();
});

it('the update popup does not tell an enrollment failure', async () => {
  shown.instance = instanceReady();
  await openPopup();
  expect(screen.queryByRole('alert')).toBeNull();
});

it('an instance install sent from the popup shows as running, with no second Update for it', async () => {
  shown.instance = instanceReady({ request: { action: 'install', phase: 'sending', target: '3.2.7', error_code: null, updated_at: '2026-11-20T07:03:17Z', following: true, installed_from: null } });
  const { instance } = await openPopup();
  expect(instance!.textContent).toContain(en.update.status.installing);
  expect(screen.queryByRole('button', { name: 'Update Studio' })).toBeNull();
  expect(screen.getByRole('button', { name: 'Update this app' })).toBeTruthy();
});

it('a member who cannot manage the instance sees its state and no way to change it', async () => {
  shown.instance = instanceReady({ can_manage: false });
  const { instance } = await openPopup();
  expect(instance!.textContent).toContain(en.update.status.available);
  expect(screen.queryByRole('button', { name: 'Update Studio' })).toBeNull();
  fireEvent.click(screen.getByRole('button', { name: 'Studio' }));
  expect(instance!.querySelector('[role="switch"]')).toBeNull();
});

it("on this computer's own instance, or under a shell that reports no instance, the popup stays the single panel", async () => {
  await openPopup();
  expect(document.querySelector('[data-update-subject]')).toBeNull();
  expect(screen.getByRole('button', { name: en.update.action.update })).toBeTruthy();
});

// The back button's edge follows the native logical origin and keeps its own inset; missing projection retains web/nonmac spacing.
it.each(['12px', '19.5px', ''])('uses the configured back-header inset %s without changing the content column', async value => {
  document.documentElement.style.setProperty('--shell-window-controls-left', value);
  const i18n = createInstance(); await i18n.init({ lng: 'en', resources: { en: { translation: en } } });
  const { container } = render(<I18nextProvider i18n={i18n}><AccountApp /></I18nextProvider>);
  const button = screen.getByRole('button', { name: en.desktopAccount.backWorkbench });
  expect(button.closest('header')!.style.paddingLeft).toBe(value ? 'var(--shell-window-controls-left)' : '');
  expect(button.classList.contains('pl-0')).toBe(false);
  expect(container.querySelector('main')!.classList.contains('px-10')).toBe(true);
  document.documentElement.style.removeProperty('--shell-window-controls-left');
});

it('the instances card sends the existing sign-out action without opening account details or a confirmation', async () => {
  window.history.replaceState(null, '', '/account/index.html?view=instances');
  const i18n = createInstance(); await i18n.init({ lng: 'en', resources: { en: { translation: en } } });
  render(<I18nextProvider i18n={i18n}><AccountApp /></I18nextProvider>);
  fireEvent.click(screen.getByText('max@example.test'));
  expect(send).not.toHaveBeenCalled();
  expect(document.querySelector('[data-account-details]')).toBeNull();
  fireEvent.click(screen.getByRole('button', { name: en.desktopClient.signOut }));
  expect(send).toHaveBeenCalledExactlyOnceWith({ type: 'sign_out' });
  expect(document.querySelector('[data-account-sign-out]')).toBeTruthy();
  expect(screen.queryByRole('dialog')).toBeNull();
});

it('shows Signing out while signing out from Account or retrying after failure', async () => {
  window.history.replaceState(null, '', '/account/index.html?view=account');
  const pending: Array<(value: unknown) => void> = [];
  const defer = () => new Promise((resolve) => { pending.push(resolve); }) as never;
  send.mockImplementationOnce(defer).mockImplementationOnce(defer).mockImplementationOnce(defer);
  const i18n = createInstance(); await i18n.init({ lng: 'en', resources: { en: { translation: en } } });
  render(<I18nextProvider i18n={i18n}><AccountApp /></I18nextProvider>);

  fireEvent.click(screen.getByRole('button', { name: en.desktopClient.signOut }));
  expect(send).toHaveBeenCalledExactlyOnceWith({ type: 'sign_out' });
  expect(screen.getByRole('heading', { level: 1 }).textContent).toBe(en.desktopAccount.signingOut);
  expect(screen.queryByText(en.desktopAccount.signOutReturn)).toBeNull();
  expect(screen.queryByRole('alert')).toBeNull();

  // Pressing Back while sign-out is still running keeps the Signing out heading
  // until sign-out actually settles.
  fireEvent.click(within(document.querySelector('[data-account-sign-out]') as HTMLElement).getByRole('button', { name: en.desktopAccount.backWorkbench }));
  expect(send).toHaveBeenCalledWith({ type: 'cancel' });
  expect(screen.getByRole('heading', { level: 1 }).textContent).toBe(en.desktopAccount.signingOut);
  expect(screen.queryByText(en.desktopAccount.signOutReturn)).toBeNull();
  await act(async () => { pending.splice(1, 1)[0](null); });

  // First attempt fails -> heading falls back to Sign out, return copy, alert and Retry appear.
  await act(async () => { pending.shift()!({ ok: false, error: { code: 'window_unavailable' }, state: { generation: 4 } }); });
  expect(screen.getByRole('heading', { level: 1 }).textContent).toBe(en.desktopClient.signOut);
  expect(screen.getByText(en.desktopAccount.signOutReturn)).toBeTruthy();
  expect(screen.getByRole('alert')).toBeTruthy();

  // Clicking Retry switches back to Signing out while the retry is in flight.
  fireEvent.click(screen.getByRole('button', { name: en.common.retry }));
  expect(send).toHaveBeenCalledTimes(3);
  expect(screen.getByRole('heading', { level: 1 }).textContent).toBe(en.desktopAccount.signingOut);
  expect(screen.queryByText(en.desktopAccount.signOutReturn)).toBeNull();
  expect(screen.queryByRole('alert')).toBeNull();
  await act(async () => { pending.shift()!({ ok: true, state: { generation: 5 } }); });
});

it('shows Opening on This device while returning local and reports failure on its row', async () => {
  window.history.replaceState(null, '', '/account/index.html?view=instances');
  let finish!: (value: unknown) => void;
  send.mockImplementationOnce(() => new Promise((resolve) => { finish = resolve; }) as never);
  const i18n = createInstance(); await i18n.init({ lng: 'en', resources: { en: { translation: en } } });
  render(<I18nextProvider i18n={i18n}><AccountApp /></I18nextProvider>);

  const localRow = document.querySelector('[data-instance-id="local"]')!;
  fireEvent.click(localRow.querySelector('button')!);
  expect(send).toHaveBeenCalledExactlyOnceWith({ type: 'return_local' });
  expect(localRow.querySelector('[role="status"]')!.textContent).toBe(en.desktopAccount.opening);
  expect(localRow.querySelector('svg.animate-spin')).toBeTruthy();
  expect(document.querySelector('[data-instance-mask]')).toBeTruthy();

  await act(async () => { finish({ ok: false, error: { code: 'window_unavailable' }, state: { generation: 4 } }); });
  expect(localRow.querySelector('[role="status"]')).toBeNull();
  expect(document.querySelector('[data-instance-mask]')).toBeNull();
  expect(localRow.querySelector('[role="alert"]')!.textContent).toBe(en.desktopAccount.errors.request);
  expect(within(localRow as HTMLElement).getByRole('button', { name: en.common.retry })).toBeTruthy();
});

it.each([['en', en], ['zh', zh]] as const)(
  'credentials_unavailable when this sign-in could not be saved says signed in but not remembered, not a network error (%s)',
  async (lng, copy) => {
    window.history.replaceState(null, '', '/account/index.html?view=account');
    shown.stateOverride = {
      account: { status: 'verifying', identity: null, email: 'max@example.test', gate: null, methods: [] },
      connection: { status: 'local', committed: { kind: 'local', name: 'This computer', instance_id: null }, pending: null },
      enrollment: { status: 'unknown', instance_id: null, error_code: null },
    };
    const signedInUnsaved: Partial<DesktopClientState> = {
      generation: 5,
      account: { status: 'signed_in', identity: { id: 'fixture', email: 'max@example.test' }, email: 'max@example.test', gate: null, methods: [] },
      connection: { status: 'local', committed: { kind: 'local', name: 'This computer', instance_id: null }, pending: null },
      enrollment: { status: 'unknown', instance_id: null, error_code: 'credentials_unavailable' },
    };
    const i18n = createInstance(); await i18n.init({ lng, resources: { [lng]: { translation: copy } } });
    send.mockImplementation(async (action: { type: string }) => {
      if (action.type === 'verify_otp') {
        shown.stateOverride = signedInUnsaved;
        bridge.error = 'credentials_unavailable';
        return { version: 1, request_id: 'r1', ok: false, state: signedInUnsaved, error: { code: 'credentials_unavailable' } };
      }
      return null;
    });
    const view = render(<I18nextProvider i18n={i18n}><AccountApp /></I18nextProvider>);
    await act(async () => {
      fireEvent.change(document.querySelector('#mobile-login-code')!, { target: { value: '123456' } });
    });
    await act(async () => {
      view.rerender(<I18nextProvider i18n={i18n}><AccountApp /></I18nextProvider>);
    });
    expect(screen.getByRole('alert').textContent).toBe(copy.desktopAccount.errors.credentialsNotSaved);
    expect(screen.queryByText(copy.desktopAccount.errors.request)).toBeNull();
  },
);

it.each([['en', en], ['zh', zh]] as const)(
  'stale credentials_unavailable from launch restore does not say not remembered after a successful saved sign-in (%s)',
  async (lng, copy) => {
    window.history.replaceState(null, '', '/account/index.html?view=account');
    shown.stateOverride = {
      account: { status: 'verifying', identity: null, email: 'max@example.test', gate: null, methods: [] },
      connection: { status: 'local', committed: { kind: 'local', name: 'This computer', instance_id: null }, pending: null },
      enrollment: { status: 'unknown', instance_id: null, error_code: 'credentials_unavailable' },
    };
    const signedInSaved: Partial<DesktopClientState> = {
      generation: 5,
      account: { status: 'signed_in', identity: { id: 'fixture', email: 'max@example.test' }, email: 'max@example.test', gate: null, methods: [] },
      connection: { status: 'local', committed: { kind: 'local', name: 'This computer', instance_id: null }, pending: null },
      // Native keeps enrollment.error_code across persist; the page must not show "not remembered" or a network error.
      enrollment: { status: 'unknown', instance_id: null, error_code: 'credentials_unavailable' },
    };
    const i18n = createInstance(); await i18n.init({ lng, resources: { [lng]: { translation: copy } } });
    send.mockImplementation(async (action: { type: string }) => {
      if (action.type === 'verify_otp') {
        shown.stateOverride = signedInSaved;
        bridge.error = null;
        return { version: 1, request_id: 'r1', ok: true, state: signedInSaved };
      }
      return null;
    });
    const view = render(<I18nextProvider i18n={i18n}><AccountApp /></I18nextProvider>);
    await act(async () => {
      fireEvent.change(document.querySelector('#mobile-login-code')!, { target: { value: '123456' } });
    });
    await act(async () => {
      view.rerender(<I18nextProvider i18n={i18n}><AccountApp /></I18nextProvider>);
    });
    expect(document.querySelector('[data-account-details]')).toBeTruthy();
    expect(screen.queryByRole('alert')).toBeNull();
    expect(screen.queryByText(copy.desktopAccount.errors.credentialsNotSaved)).toBeNull();
    expect(screen.queryByText(copy.desktopAccount.errors.request)).toBeNull();
  },
);

it.each([['en', en], ['zh', zh]] as const)(
  'credentials_unavailable from an earlier instance switch does not say not remembered on the Account page (%s)',
  async (lng, copy) => {
    window.history.replaceState(null, '', '/account/index.html?view=account');
    shown.stateOverride = {
      connection: { status: 'local', committed: { kind: 'local', name: 'This computer', instance_id: null }, pending: null },
      enrollment: { status: 'unknown', instance_id: null, error_code: 'credentials_unavailable' },
    };
    const i18n = createInstance(); await i18n.init({ lng, resources: { [lng]: { translation: copy } } });
    render(<I18nextProvider i18n={i18n}><AccountApp /></I18nextProvider>);
    expect(document.querySelector('[data-account-details]')).toBeTruthy();
    expect(screen.queryByRole('alert')).toBeNull();
    expect(screen.queryByText(copy.desktopAccount.errors.credentialsNotSaved)).toBeNull();
    expect(screen.queryByText(copy.desktopAccount.errors.request)).toBeNull();
  },
);

it.each([['en', en], ['zh', zh]] as const)(
  'credentials_unavailable newly set during TOTP enrollment shows signed in but not remembered on recovery codes (%s)',
  async (lng, copy) => {
    window.history.replaceState(null, '', '/account/index.html?view=account');
    shown.stateOverride = {
      account: { status: 'second_factor_required', identity: null, email: 'max@example.test', gate: 'enroll', methods: [] },
      connection: { status: 'local', committed: { kind: 'local', name: 'This computer', instance_id: null }, pending: null },
      enrollment: { status: 'unknown', instance_id: null, error_code: null },
    };
    const enrolledUnsaved: Partial<DesktopClientState> = {
      generation: 4,
      account: { status: 'signed_in', identity: { id: 'fixture', email: 'max@example.test' }, email: 'max@example.test', gate: null, methods: [] },
      connection: { status: 'local', committed: { kind: 'local', name: 'This computer', instance_id: null }, pending: null },
      enrollment: { status: 'unknown', instance_id: null, error_code: 'credentials_unavailable' },
    };
    const i18n = createInstance(); await i18n.init({ lng, resources: { [lng]: { translation: copy } } });
    send.mockImplementation(async (action: { type: string }) => {
      if (action.type === 'begin_totp_enrollment') {
        return { version: 1, request_id: 'r0', ok: true, state: { generation: 4 }, result: { type: 'totp_enrollment', uri: 'otpauth://totp/test', qrSvg: '<svg/>', secret: 'SECRET' } };
      }
      if (action.type === 'finish_totp_enrollment') {
        shown.stateOverride = enrolledUnsaved;
        return {
          version: 1, request_id: 'r1', ok: true, state: enrolledUnsaved,
          result: { type: 'totp_enrolled', method: { id: 'm1', kind: 'totp', name: 'Auth', createdAt: '2026-12-31T00:00:00Z', lastUsedAt: null }, recoveryCodes: ['ABCD-1234'] },
        };
      }
      return null;
    });
    const view = render(<I18nextProvider i18n={i18n}><AccountApp /></I18nextProvider>);
    fireEvent.click(screen.getByRole('button', { name: copy.desktopAccount.addAuthenticator }));
    await waitFor(() => expect(document.querySelector('#factor-code')).toBeTruthy());
    fireEvent.change(document.querySelector('#factor-code')!, { target: { value: '123456' } });
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: copy.desktopAccount.finishFactor }));
    });
    await act(async () => {
      view.rerender(<I18nextProvider i18n={i18n}><AccountApp /></I18nextProvider>);
    });
    expect(screen.getByText('ABCD-1234')).toBeTruthy();
    expect(screen.getByRole('alert').textContent).toBe(copy.desktopAccount.errors.credentialsNotSaved);
  },
);

it.each([['en', en], ['zh', zh]] as const)(
  'credentials_unavailable when opening another instance says not opened on that instance row, not a network error (%s)',
  async (lng, copy) => {
    window.history.replaceState(null, '', '/account/index.html?view=instances');
    shown.stateOverride = {
      connection: { status: 'local', committed: { kind: 'local', name: 'This computer', instance_id: null }, pending: null },
      enrollment: { status: 'unknown', instance_id: null, error_code: null },
      catalog: {
        status: 'ready',
        instances: [{
          id: 'studio', name: 'Studio', host: 'studio.avibe.bot', url: 'https://studio.avibe.bot',
          relationship: 'owner', owner_email: null, available: true,
        }],
      },
    };
    let finish!: (value: unknown) => void;
    send.mockImplementationOnce(() => new Promise((resolve) => { finish = resolve; }) as never);
    const i18n = createInstance(); await i18n.init({ lng, resources: { [lng]: { translation: copy } } });
    render(<I18nextProvider i18n={i18n}><AccountApp /></I18nextProvider>);

    const studioRow = document.querySelector('[data-instance-id="studio"]')!;
    fireEvent.click(studioRow.querySelector('button')!);
    await act(async () => { finish({ ok: false, error: { code: 'credentials_unavailable' }, state: { generation: 4 } }); });
    expect(studioRow.querySelector('[role="alert"]')!.textContent).toBe(copy.desktopAccount.errors.credentialsSwitchNotSaved);
    expect(screen.queryByText(copy.desktopAccount.errors.request)).toBeNull();
  },
);

it.each([['en', en], ['zh', zh]] as const)(
  'credentials_unavailable on switch recovery view (signed in) says not opened, not a network error (%s)',
  async (lng, copy) => {
    window.history.replaceState(null, '', '/account/index.html?view=sign-out');
    shown.stateOverride = {
      connection: { status: 'local', committed: { kind: 'local', name: 'This computer', instance_id: null }, pending: null },
      enrollment: { status: 'unknown', instance_id: null, error_code: 'credentials_unavailable' },
    };
    const i18n = createInstance(); await i18n.init({ lng, resources: { [lng]: { translation: copy } } });
    render(<I18nextProvider i18n={i18n}><AccountApp /></I18nextProvider>);
    expect(screen.getByRole('alert').textContent).toBe(copy.desktopAccount.errors.credentialsSwitchNotSaved);
  },
);

it.each([['en', en], ['zh', zh]] as const)(
  'credentials_unavailable when sign-out could not clear says signed out and press Retry, not a network error (%s)',
  async (lng, copy) => {
    window.history.replaceState(null, '', '/account/index.html?view=sign-out');
    shown.stateOverride = {
      account: { status: 'signed_out', identity: null, email: null, gate: null, methods: [] },
      connection: { status: 'local', committed: { kind: 'local', name: 'This computer', instance_id: null }, pending: null },
      enrollment: { status: 'unknown', instance_id: null, error_code: 'credentials_unavailable' },
    };
    const i18n = createInstance(); await i18n.init({ lng, resources: { [lng]: { translation: copy } } });
    render(<I18nextProvider i18n={i18n}><AccountApp /></I18nextProvider>);
    expect(screen.getByRole('alert').textContent).toBe(copy.desktopAccount.errors.credentialsNotCleared);
    expect(screen.getByRole('button', { name: copy.common.retry })).toBeTruthy();
    expect(screen.queryByText(copy.desktopAccount.errors.request)).toBeNull();
  },
);
