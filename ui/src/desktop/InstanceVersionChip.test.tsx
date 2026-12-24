// @vitest-environment jsdom
// ui/design: update/instance-and-app. The chip beside another computer's name is that instance's version,
// from the instance's own page. An update of the instance must show as running there until it ends, with the
// panel closed and whoever started it (the shell's panel is another window; another device may have).
import { act, cleanup, render, screen } from '@testing-library/react';
import { createInstance } from 'i18next';
import { I18nextProvider } from 'react-i18next';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import en from '../i18n/en.json';
import type { VersionInfo } from '../context/ApiContext';
import { InstanceVersionChip } from './InstanceVersionChip';

const api = vi.hoisted(() => ({ getVersion: vi.fn<(options?: unknown) => Promise<Partial<VersionInfo>>>() }));
vi.mock('../context/ApiContext', () => ({ useApi: () => api }));
const i18n = createInstance();
await i18n.init({ lng: 'en', resources: { en: { translation: en } } });
const reload = vi.fn();

beforeEach(() => {
  vi.useFakeTimers();
  api.getVersion.mockReset();
  reload.mockReset();
  vi.stubGlobal('location', { ...window.location, reload });
});
afterEach(() => {
  Object.defineProperty(document, 'visibilityState', { value: 'visible', configurable: true });
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

const idle = { current: '3.2.8rc2', latest: '3.2.8rc4', has_update: true };
const installing = { ...idle, install: { phase: 'installing' as const, target: '3.2.8rc4', started_at: '2026-11-20T07:03:17Z' } };
const mount = (appUpdate = false) => render(<I18nextProvider i18n={i18n}>
  <InstanceVersionChip name="alex" appUpdate={appUpdate} onPresent={() => {}} />
</I18nextProvider>);
const chip = () => screen.getByRole('button', { name: 'alex is on v3.2.8rc2' });
const tick = (ms = 0) => act(async () => { await vi.advanceTimersByTimeAsync(ms); });

it("turns gold when the instance or this computer's app can be updated, and stays plain when neither can", async () => {
  api.getVersion.mockResolvedValue({ current: '3.2.8rc2', latest: '3.2.8rc2', has_update: false });
  const quiet = mount();
  await tick();
  expect(chip().className).not.toContain('gold');
  quiet.unmount();
  mount(true);
  await tick();
  expect(chip().className).toContain('gold');
});

it('stays plain with no update dot when the remote instance has an active self_update_block, unless this app itself has an update', async () => {
  api.getVersion.mockResolvedValue({
    current: '3.2.12',
    latest: '3.2.13',
    has_update: true,
    self_update_block: { code: 'windows_pip_install', message: 'Use the Avibe desktop app: https://avibe.bot/#download' },
  });
  const blocked = mount(false);
  await tick();
  const btn = screen.getByRole('button', { name: 'alex is on v3.2.12' });
  expect(btn.className).not.toContain('gold');
  expect(btn.querySelector('.bg-gold')).toBeNull();
  blocked.unmount();

  // Still lights when this computer's own desktop app has an update.
  mount(true);
  await tick();
  const appBtn = screen.getByRole('button', { name: 'alex is on v3.2.12' });
  expect(appBtn.className).toContain('gold');
  expect(appBtn.querySelector('.bg-gold')).toBeTruthy();
});

it('reads the version again when the window comes back, and follows an install started elsewhere to its end', async () => {
  api.getVersion.mockResolvedValueOnce(idle);
  mount();
  await tick();
  expect(chip().querySelector('.animate-spin')).toBeNull();

  // The update was clicked in the shell's panel, another window: coming back to this one reads the version.
  api.getVersion.mockResolvedValue(installing);
  vi.setSystemTime(Date.now() + 10_000);
  await act(async () => { window.dispatchEvent(new Event('focus')); });
  await tick();
  expect(chip().querySelector('.animate-spin')).toBeTruthy();

  // The Runtime stops answering while it restarts; the chip keeps saying it is running.
  api.getVersion.mockRejectedValue(new Error('offline'));
  await tick(3000);
  expect(chip().querySelector('.animate-spin')).toBeTruthy();
  expect(reload).not.toHaveBeenCalled();

  // It answers with the new version: the page loads again, since its interface changed with it.
  api.getVersion.mockResolvedValue({ current: '3.2.8rc4', latest: '3.2.8rc4', has_update: false });
  await tick(3000);
  expect(reload).toHaveBeenCalledOnce();
});

it('keeps reading while the panel it asked for is open, so an install started there shows here at once', async () => {
  api.getVersion.mockResolvedValueOnce(idle);
  mount();
  await tick();
  // The panel is another window and holds the focus: no focus event reaches this page while it is open.
  await act(async () => { chip().click(); });
  api.getVersion.mockResolvedValue(installing);
  await tick(5000);
  expect(chip().querySelector('.animate-spin')).toBeTruthy();
});

it('stops reading for the panel once the window is back in front, also when that happens during an install', async () => {
  api.getVersion.mockResolvedValueOnce(idle);
  mount();
  await tick();
  await act(async () => { chip().click(); });
  api.getVersion.mockResolvedValue(installing);
  await tick(5000);
  // Back in the main window while the install runs; it then ends without a new version.
  vi.setSystemTime(Date.now() + 10_000);
  await act(async () => { window.dispatchEvent(new Event('focus')); });
  api.getVersion.mockResolvedValue(idle);
  await tick(3000);
  expect(chip().querySelector('.animate-spin')).toBeNull();
  const reads = api.getVersion.mock.calls.length;
  await tick(30_000);
  expect(api.getVersion.mock.calls.length).toBe(reads);
});

it('ends its reads by itself: the watch when no panel came, the follow when an install never ends', async () => {
  api.getVersion.mockResolvedValue(idle);
  mount();
  await tick();
  await act(async () => { chip().click(); });
  await tick(3 * 60_000);
  const afterWatch = api.getVersion.mock.calls.length;
  await tick(60_000);
  expect(api.getVersion.mock.calls.length).toBe(afterWatch);

  api.getVersion.mockResolvedValue(installing);
  vi.setSystemTime(Date.now() + 10_000);
  await act(async () => { window.dispatchEvent(new Event('focus')); });
  await tick(121 * 60_000);
  const afterFollow = api.getVersion.mock.calls.length;
  await tick(60_000);
  expect(api.getVersion.mock.calls.length).toBe(afterFollow);
  expect(chip().querySelector('.animate-spin')).toBeNull();
});

it('loads the page again when a read on return finds the new version before the next poll does', async () => {
  api.getVersion.mockResolvedValueOnce(installing);
  mount();
  await tick();
  // The instance restarted between two polls, and the window comes back to the front first.
  api.getVersion.mockResolvedValue({ current: '3.2.8rc4', latest: '3.2.8rc4', has_update: false });
  vi.setSystemTime(Date.now() + 10_000);
  await act(async () => { window.dispatchEvent(new Event('focus')); });
  await tick();
  expect(reload).toHaveBeenCalledOnce();
  expect(screen.queryByRole('button', { name: 'alex is on v3.2.8rc4' })).toBeNull();
});

it('loads the page again when it comes back to a version that changed without its seeing the install', async () => {
  api.getVersion.mockResolvedValueOnce(idle);
  mount();
  await tick();
  // Updated from the shell's panel, opened from the native menu: this page never saw an install running.
  api.getVersion.mockResolvedValue({ current: '3.2.8rc4', latest: '3.2.8rc4', has_update: false });
  vi.setSystemTime(Date.now() + 10_000);
  await act(async () => { window.dispatchEvent(new Event('focus')); });
  await tick();
  expect(reload).toHaveBeenCalledOnce();
});

it('goes back to offering the update when the install ends without a new version', async () => {
  api.getVersion.mockResolvedValueOnce(installing);
  mount();
  await tick();
  expect(chip().querySelector('.animate-spin')).toBeTruthy();
  api.getVersion.mockResolvedValue(idle);
  await tick(3000);
  expect(chip().querySelector('.animate-spin')).toBeNull();
  expect(chip().className).toContain('gold');
  expect(reload).not.toHaveBeenCalled();
});

it('discovers a host-started install on a desktop-managed instance without a click, pauses while hidden, holds through outage, and reconciles on recovery', async () => {
  const managedIdle: Partial<VersionInfo> = {
    current: '3.2.8rc2', desktop_version: '3.2.8rc2', latest: '3.2.8rc4', has_update: true,
    managed_by: 'desktop', phase: 'available',
    remote_request: {
      request_id: 'old-1', target: '3.2.8rc4', phase: 'failed', progress: null,
      error_code: 'install_failed', updated_at: '2026-11-20T07:00:00Z',
    },
  };
  const managedInstalling: Partial<VersionInfo> = {
    ...managedIdle,
    install: { phase: 'installing', target: '3.2.8rc4', started_at: '2026-11-20T07:03:17Z' },
  };
  const managedRestarting: Partial<VersionInfo> = {
    ...managedIdle,
    install: { phase: 'restarting', target: '3.2.8rc4', started_at: '2026-11-20T07:03:17Z' },
  };
  api.getVersion.mockResolvedValueOnce(managedIdle);
  mount();
  await tick();
  expect(chip().querySelector('.animate-spin')).toBeNull();
  expect(chip().className).toContain('gold');

  // While hidden, foreground idle polling pauses.
  Object.defineProperty(document, 'visibilityState', { value: 'hidden', configurable: true });
  await act(async () => { document.dispatchEvent(new Event('visibilitychange')); });
  const hiddenReads = api.getVersion.mock.calls.length;
  await tick(30_000);
  expect(api.getVersion).toHaveBeenCalledTimes(hiddenReads);

  // Foreground again: idle poll discovers host start with no click.
  api.getVersion.mockResolvedValue(managedIdle);
  Object.defineProperty(document, 'visibilityState', { value: 'visible', configurable: true });
  await act(async () => { document.dispatchEvent(new Event('visibilitychange')); });
  await tick();
  api.getVersion.mockResolvedValue(managedInstalling);
  await tick(15_000);
  expect(chip().querySelector('.animate-spin')).toBeTruthy();
  expect(chip().className).not.toContain('gold');

  // Transitions to restarting, then outage: stays spinning within the bounded reconnect window.
  api.getVersion.mockResolvedValue(managedRestarting);
  await tick(3000);
  expect(chip().querySelector('.animate-spin')).toBeTruthy();
  api.getVersion.mockRejectedValue(new Error('offline'));
  await tick(60_000);
  expect(chip().querySelector('.animate-spin')).toBeTruthy();
  expect(reload).not.toHaveBeenCalled();

  // Recovers on the new version: reloads cleanly.
  api.getVersion.mockResolvedValue({
    current: '3.2.8rc4', desktop_version: '3.2.8rc4', latest: '3.2.8rc4',
    has_update: false, managed_by: 'desktop', phase: 'current', install: null,
  });
  await tick(3000);
  expect(reload).toHaveBeenCalledOnce();
});

it('stops spinning after the bounded reconnect window on an unending restart outage and recovers via foreground poll without focus', async () => {
  const managedRestarting: Partial<VersionInfo> = {
    current: '3.2.8rc2', desktop_version: '3.2.8rc2', latest: '3.2.8rc4', has_update: true,
    managed_by: 'desktop', phase: 'available',
    install: { phase: 'restarting', target: '3.2.8rc4', started_at: '2026-11-20T07:03:17Z' },
  };
  api.getVersion.mockResolvedValueOnce(managedRestarting);
  mount();
  await tick();
  expect(chip().querySelector('.animate-spin')).toBeTruthy();

  api.getVersion.mockRejectedValue(new Error('offline'));
  await tick(125_000);
  expect(chip().querySelector('.animate-spin')).toBeNull();
  // Fast 3 s follow stopped (no reads over 10 s), while the 15 s foreground recovery poll stays active.
  const callsAfterTimeout = api.getVersion.mock.calls.length;
  await tick(10_000);
  expect(api.getVersion).toHaveBeenCalledTimes(callsAfterTimeout);

  // Host returns rolled back on the same version: the 15 s foreground recovery read reconciles without focus.
  api.getVersion.mockResolvedValue({
    current: '3.2.8rc2', desktop_version: '3.2.8rc2', latest: '3.2.8rc4',
    has_update: true, managed_by: 'desktop', phase: 'available', install: null,
  });
  await tick(5000);
  expect(chip().querySelector('.animate-spin')).toBeNull();
  expect(chip().className).toContain('gold');
  expect(reload).not.toHaveBeenCalled();
});

it('keeps following a standalone restart outage past 120 s and reloads when the Runtime answers', async () => {
  api.getVersion.mockResolvedValueOnce({
    ...idle,
    install: { phase: 'restarting' as const, target: '3.2.8rc4', started_at: '2026-11-20T07:03:17Z' },
  });
  mount();
  await tick();
  expect(chip().querySelector('.animate-spin')).toBeTruthy();

  api.getVersion.mockRejectedValue(new Error('offline'));
  await tick(130_000);
  expect(chip().querySelector('.animate-spin')).toBeTruthy();

  api.getVersion.mockResolvedValue({ current: '3.2.8rc4', latest: '3.2.8rc4', has_update: false });
  await tick(3000);
  expect(reload).toHaveBeenCalledOnce();
});
