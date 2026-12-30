/** @vitest-environment jsdom */

import { StrictMode } from 'react';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { InstanceAuthorizationContext } from '@/context/InstanceAuthorizationContext';
import { defaultPartnerMailboxClient } from '@/components/workbench/letters/partnerMailboxApi';
import { DENIED_INSTANCE_CAPABILITIES } from '@/lib/sessionInfo';
import i18n from '../../i18n';
import en from '../../i18n/en.json';
import zh from '../../i18n/zh.json';
import { devicesApi } from './api';
import { ConnectionPage } from './ConnectionPage';
import { DevicesPage } from './DevicesPage';
import { said } from './testText';
import type { Device } from './types';
import type { DevicesSnapshot } from './wire';

const toasts = vi.hoisted(() => ({ show: vi.fn() }));
vi.mock('@/context/ToastContext', () => ({ useToast: () => ({ showToast: toasts.show }) }));

const HOST = 'max-app.avibe.bot';
const macbook: Device = {
  id: 'host',
  group: 'mine',
  kind: 'host',
  name: 'MacBook Pro',
  client: { kind: 'runtime' },
  self: true,
  functions: [{ kind: 'computerUse', status: 'ready' }],
};

const baseSnapshot = (): DevicesSnapshot => ({
  devices: [macbook],
  unlinkedHealth: [],
  signedOut: [],
  bulk: null,
  deviceClearAction: 'health',
});

function LocationSpy() {
  const location = useLocation();
  return <div data-testid="loc">{`${location.pathname}${location.hash}`}</div>;
}

function mountDevices(path = '/settings/remote-access') {
  const capabilities = {
    ...DENIED_INSTANCE_CAPABILITIES,
    can_manage_instance: true,
    is_instance_owner: true,
  };
  return render(
    <InstanceAuthorizationContext.Provider
      value={{ remote: false, instanceKind: 'personal', instanceRole: 'owner', capabilities }}
    >
      <MemoryRouter initialEntries={[path]}>
        <Routes>
          <Route path="/settings/remote-access" element={<><DevicesPage /><LocationSpy /></>} />
          <Route path="/settings/remote-access/connection" element={<LocationSpy />} />
        </Routes>
      </MemoryRouter>
    </InstanceAuthorizationContext.Provider>,
  );
}

function mountConnection(letters?: boolean) {
  const capabilities = {
    ...DENIED_INSTANCE_CAPABILITIES,
    can_manage_instance: true,
    is_instance_owner: true,
  };
  return render(
    <InstanceAuthorizationContext.Provider
      value={{ remote: false, instanceKind: 'personal', instanceRole: 'owner', capabilities, letters }}
    >
      <MemoryRouter initialEntries={['/settings/remote-access/connection']}>
        <Routes>
          <Route path="/settings/remote-access/connection" element={<><ConnectionPage /><LocationSpy /></>} />
          <Route path="/settings/remote-access" element={<LocationSpy />} />
        </Routes>
      </MemoryRouter>
    </InstanceAuthorizationContext.Provider>,
  );
}

describe('Remote access avault recovery · Devices & Connection', () => {
  const originalExecCommand = document.execCommand;
  const originalClipboard = navigator.clipboard;

  beforeEach(async () => {
    // Explicit clipboard isolation on the host Mac: stub both native and fallback paths.
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: { writeText: vi.fn().mockResolvedValue(undefined) },
    });
    document.execCommand = vi.fn(() => true);

    await i18n.changeLanguage('zh');
    toasts.show.mockReset();
    vi.spyOn(devicesApi, 'devices').mockResolvedValue(baseSnapshot());
    vi.spyOn(devicesApi, 'activity').mockResolvedValue({ items: [], nextCursor: null });
    vi.spyOn(devicesApi, 'address').mockResolvedValue({
      hostname: HOST,
      eligible: true,
      retired: [],
      healthConnected: false,
    });
    vi.spyOn(devicesApi, 'rebindOffered').mockResolvedValue(true);
    vi.spyOn(devicesApi, 'loginSession').mockResolvedValue({
      ok: true,
      state: 'healthy',
      runtime_manager: 'cli',
    });
  });

  afterEach(() => {
    cleanup();
    vi.useRealTimers();
    vi.restoreAllMocks();
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: originalClipboard,
    });
    document.execCommand = originalExecCommand;
  });

  it('keeps toggle ON while Keychain is locked, runs the 1.5s unlock loop, shows Connecting, then fires one restored toast', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    let healthState: 'needs_mac_approval' | 'ok' = 'needs_mac_approval';
    let tunnelStatus: Record<string, unknown> = {
      ok: true,
      enabled: true,
      paired: true,
      running: false,
      pid_state: 'none',
      public_url: `https://${HOST}`,
    };
    vi.spyOn(devicesApi, 'status').mockImplementation(async () => tunnelStatus as never);
    vi.spyOn(devicesApi, 'health').mockImplementation(async () => ({
      state: healthState,
      affected_platforms: [],
      remote_access: healthState,
    }));
    const authorizeSpy = vi.spyOn(devicesApi, 'authorizeAvault').mockResolvedValue({
      ok: true,
      required: true,
      detected_at: '2026-12-23T00:00:00Z',
      attempt: { state: 'running', started_at: '2026-12-23T00:01:00Z' },
    });
    const pollSpy = vi.spyOn(devicesApi, 'avaultAuthorization').mockResolvedValueOnce({
      ok: true,
      required: true,
      detected_at: '2026-12-23T00:00:00Z',
      attempt: { state: 'running', started_at: '2026-12-23T00:01:00Z' },
    }).mockResolvedValueOnce({
      ok: true,
      required: false,
      detected_at: null,
      attempt: { state: 'succeeded', started_at: '2026-12-23T00:01:00Z', finished_at: '2026-12-23T00:01:03Z' },
    });

    mountDevices();

    expect(await screen.findByText(zh.devices.reach.held.statusLocked)).toBeTruthy();
    expect(screen.getByText(zh.devices.reach.held.lockedLead)).toBeTruthy();
    // Switch stays ON while paused.
    expect(screen.getByRole('switch').getAttribute('aria-checked')).toBe('true');

    const unlockButton = screen.getByRole('button', { name: zh.devices.reach.held.unlockAction });
    fireEvent.click(unlockButton);

    await waitFor(() => expect(authorizeSpy).toHaveBeenCalledTimes(1));
    expect(await screen.findByText(zh.devices.reach.held.unlockingLead)).toBeTruthy();

    // First 1.5s poll: still running.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1_500);
    });
    expect(pollSpy).toHaveBeenCalledTimes(1);

    // Second 1.5s poll: succeeded, health flips ok while tunnel is still starting (no connections yet).
    healthState = 'ok';
    tunnelStatus = {
      ok: true,
      enabled: true,
      paired: true,
      running: true,
      pid_state: 'cloudflared',
      public_url: `https://${HOST}`,
      tunnel_quality: {
        state: 'unknown',
        sampled_at: new Date().toISOString(),
        ha_connections: 0,
        recovery: { state: 'idle' },
      },
    };
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1_500);
    });
    // Must say "正在连接…" instead of "连不上 Cloudflare".
    expect(await screen.findByText(zh.devices.reach.connecting)).toBeTruthy();
    expect(screen.queryByText(zh.devices.reach.down)).toBeNull();
    expect(toasts.show).not.toHaveBeenCalled();

    // Tunnel connects: card returns to good and fires one restored toast.
    tunnelStatus = {
      ok: true,
      enabled: true,
      paired: true,
      running: true,
      pid_state: 'cloudflared',
      public_url: `https://${HOST}`,
      tunnel_quality: {
        state: 'good',
        sampled_at: new Date().toISOString(),
        ha_connections: 4,
        rtt_ms: { median: 85 },
        recovery: { state: 'idle' },
      },
    };
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2_100);
    });
    await waitFor(() => expect(toasts.show).toHaveBeenCalledWith(zh.devices.reach.held.restoredToast, 'success'));
    expect(toasts.show).toHaveBeenCalledTimes(1);
  });

  it.each([
    ['not_completed', zh.devices.reach.held.failureReason.not_completed],
    ['timed_out', zh.devices.reach.held.failureReason.timed_out],
    ['avault_missing', zh.devices.reach.held.failureReason.avault_missing],
    ['avault_upgrade_required', zh.devices.reach.held.failureReason.avault_upgrade_required],
    ['failed', zh.devices.reach.held.failureReason.failed],
  ] as const)('maps unlock failure reason %s cleanly with Try again', async (reason, expectedText) => {
    vi.spyOn(devicesApi, 'status').mockResolvedValue({
      ok: true,
      enabled: true,
      paired: true,
      running: false,
      pid_state: 'none',
      public_url: `https://${HOST}`,
    } as never);
    vi.spyOn(devicesApi, 'health').mockResolvedValue({
      state: 'needs_mac_approval',
      affected_platforms: [],
      remote_access: 'needs_mac_approval',
    });
    vi.spyOn(devicesApi, 'authorizeAvault').mockResolvedValue({
      ok: true,
      required: true,
      detected_at: '2026-12-23T00:00:00Z',
      attempt: { state: 'failed', reason },
    });

    mountDevices();
    fireEvent.click(await screen.findByRole('button', { name: zh.devices.reach.held.unlockAction }));

    expect(await screen.findByText(zh.devices.reach.held.failedLead)).toBeTruthy();
    expect(screen.getByText(new RegExp(expectedText.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')))).toBeTruthy();
    expect(screen.getByRole('button', { name: zh.devices.reach.held.tryAgain })).toBeTruthy();
  });

  it('switches locked card directly to outside/stale row with no button on no_gui_session / stale_login_session', async () => {
    vi.spyOn(devicesApi, 'status').mockResolvedValue({
      ok: true,
      enabled: true,
      paired: true,
      running: false,
      pid_state: 'none',
      public_url: `https://${HOST}`,
    } as never);
    vi.spyOn(devicesApi, 'health').mockResolvedValue({
      state: 'needs_mac_approval',
      affected_platforms: [],
      remote_access: 'needs_mac_approval',
    });
    vi.spyOn(devicesApi, 'loginSession').mockResolvedValue({
      ok: true,
      state: 'stale_login_session',
      runtime_manager: 'desktop',
    });
    vi.spyOn(devicesApi, 'authorizeAvault').mockResolvedValue({
      ok: true,
      required: true,
      detected_at: '2026-12-23T00:00:00Z',
      attempt: { state: 'failed', reason: 'stale_login_session' },
    });

    mountDevices();
    fireEvent.click(await screen.findByRole('button', { name: zh.devices.reach.held.unlockAction }));

    expect(await screen.findByText(zh.devices.reach.held.outsideLeadDesktop)).toBeTruthy();
    expect(screen.queryByRole('button', { name: zh.devices.reach.held.tryAgain })).toBeNull();
    expect(screen.queryByRole('button', { name: zh.devices.reach.held.unlockAction })).toBeNull();
  });

  it('shows cli vs desktop step for outside_gui_session with no unlock button, and shows no headless row for plain_headless', async () => {
    vi.spyOn(devicesApi, 'status').mockResolvedValue({
      ok: true,
      enabled: true,
      paired: true,
      running: false,
      pid_state: 'none',
      public_url: `https://${HOST}`,
    } as never);
    vi.spyOn(devicesApi, 'health').mockResolvedValue({
      state: 'outside_gui_session',
      affected_platforms: [],
      remote_access: 'outside_gui_session',
    });
    vi.spyOn(devicesApi, 'loginSession').mockResolvedValue({
      ok: true,
      state: 'outside_gui_session',
      runtime_manager: 'cli',
    });

    const first = mountDevices();
    expect(await screen.findByText(zh.devices.reach.held.statusOutside)).toBeTruthy();
    expect(screen.getByText('vibe restart')).toBeTruthy();
    expect(screen.queryByRole('button', { name: zh.devices.reach.held.unlockAction })).toBeNull();
    first.unmount();

    // plain_headless: Devices page stays completely clean (no headless row).
    vi.spyOn(devicesApi, 'status').mockResolvedValue({
      ok: true,
      enabled: true,
      paired: true,
      running: true,
      pid_state: 'cloudflared',
      public_url: `https://${HOST}`,
      tunnel_quality: { state: 'good', connections: 4, rtt_ms: 40, recovery: { state: 'idle' } },
    } as never);
    vi.spyOn(devicesApi, 'health').mockResolvedValue({
      state: 'ok',
      affected_platforms: [],
      remote_access: 'ok',
      remote_access_storage: 'plain_headless',
    });

    mountDevices();
    expect(await screen.findByText(HOST)).toBeTruthy();
    expect(screen.queryByText(zh.settings.remoteAccessStorage.description)).toBeNull();
  });

  it('holds unlocking state during post-unlock /api/health lag without snapping back to Paused', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    let healthPollsAfterSucceeded = 0;
    let healthState: 'needs_mac_approval' | 'ok' = 'needs_mac_approval';
    let tunnelStatus: Record<string, unknown> = {
      ok: true,
      enabled: true,
      paired: true,
      running: false,
      pid_state: 'none',
      public_url: `https://${HOST}`,
    };
    vi.spyOn(devicesApi, 'status').mockImplementation(async () => tunnelStatus as never);
    vi.spyOn(devicesApi, 'health').mockImplementation(async () => ({
      state: healthState,
      affected_platforms: [],
      remote_access: healthState,
    }));
    vi.spyOn(devicesApi, 'avaultAuthorization').mockResolvedValue({
      ok: true,
      required: true,
      detected_at: '2026-12-23T00:00:00Z',
      attempt: null,
    });
    vi.spyOn(devicesApi, 'authorizeAvault').mockResolvedValue({
      ok: true,
      required: false,
      detected_at: null,
      attempt: { state: 'succeeded', started_at: '2026-12-23T00:01:00Z', finished_at: '2026-12-23T00:01:01Z' },
    });

    mountDevices();
    fireEvent.click(await screen.findByRole('button', { name: zh.devices.reach.held.unlockAction }));

    // Immediately after `succeeded`, /api/health still lags behind with `needs_mac_approval`:
    // card MUST stay on "在这台 Mac 的屏幕上完成解锁", NOT snap back to "这台电脑仍然绑定着".
    expect(await screen.findByText(zh.devices.reach.held.unlockingLead)).toBeTruthy();
    expect(screen.queryByText(zh.devices.reach.held.lockedLead)).toBeNull();

    // First 1.5s settle poll: health still lagging -> stays unlocking.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1_500);
      healthPollsAfterSucceeded += 1;
    });
    expect(healthPollsAfterSucceeded).toBe(1);
    expect(screen.getByText(zh.devices.reach.held.unlockingLead)).toBeTruthy();

    // Second 1.5s settle poll: health finally flips ok -> transitions cleanly to Connecting.
    healthState = 'ok';
    tunnelStatus = {
      ok: true,
      enabled: true,
      paired: true,
      running: true,
      pid_state: 'cloudflared',
      public_url: `https://${HOST}`,
      tunnel_quality: {
        state: 'unknown',
        sampled_at: new Date().toISOString(),
        ha_connections: 0,
        recovery: { state: 'idle' },
      },
    };
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1_500);
    });
    expect(await screen.findByText(zh.devices.reach.connecting)).toBeTruthy();
  });

  it('joins an already-running unlock started elsewhere (e.g. macOS notification) and follows external recovery', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    let healthState: 'needs_mac_approval' | 'ok' = 'needs_mac_approval';
    let tunnelStatus: Record<string, unknown> = {
      ok: true,
      enabled: true,
      paired: true,
      running: false,
      pid_state: 'none',
      public_url: `https://${HOST}`,
    };
    vi.spyOn(devicesApi, 'status').mockImplementation(async () => tunnelStatus as never);
    vi.spyOn(devicesApi, 'health').mockImplementation(async () => ({
      state: healthState,
      affected_platforms: [],
      remote_access: healthState,
    }));
    vi.spyOn(devicesApi, 'avaultAuthorization').mockResolvedValue({
      ok: true,
      required: true,
      detected_at: '2026-12-23T00:00:00Z',
      attempt: { state: 'running', started_at: '2026-12-23T00:01:00Z' },
    });

    mountDevices();
    // Without clicking anything on this page, it joins the running attempt directly.
    expect(await screen.findByText(zh.devices.reach.held.unlockingLead)).toBeTruthy();

    // External unlock completes -> health turns ok while tunnel is still starting.
    healthState = 'ok';
    tunnelStatus = {
      ok: true,
      enabled: true,
      paired: true,
      running: true,
      pid_state: 'cloudflared',
      public_url: `https://${HOST}`,
      tunnel_quality: {
        state: 'unknown',
        sampled_at: new Date().toISOString(),
        ha_connections: 0,
        recovery: { state: 'idle' },
      },
    };
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1_500);
    });
    expect(await screen.findByText(zh.devices.reach.connecting)).toBeTruthy();
    expect(screen.queryByText(zh.devices.reach.down)).toBeNull();

    // Tunnel connects -> fires restored toast.
    tunnelStatus = {
      ok: true,
      enabled: true,
      paired: true,
      running: true,
      pid_state: 'cloudflared',
      public_url: `https://${HOST}`,
      tunnel_quality: {
        state: 'good',
        sampled_at: new Date().toISOString(),
        ha_connections: 4,
        rtt_ms: { median: 55 },
        recovery: { state: 'idle' },
      },
    };
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2_100);
    });
    await waitFor(() => expect(toasts.show).toHaveBeenCalledWith(zh.devices.reach.held.restoredToast, 'success'));
  });

  it('joins an external running unlock on an already-open Devices page under React StrictMode', async () => {
    vi.spyOn(document, 'hasFocus').mockReturnValue(true);
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });
    let authAttempt: { state: 'running'; started_at: string } | null = null;
    vi.spyOn(devicesApi, 'status').mockResolvedValue({
      ok: true,
      enabled: true,
      paired: true,
      running: false,
      pid_state: 'none',
      public_url: `https://${HOST}`,
    } as never);
    vi.spyOn(devicesApi, 'health').mockResolvedValue({
      state: 'needs_mac_approval',
      affected_platforms: [],
      remote_access: 'needs_mac_approval',
    });
    vi.spyOn(devicesApi, 'avaultAuthorization').mockImplementation(async () => ({
      ok: true,
      required: true,
      detected_at: '2026-12-23T00:00:00Z',
      attempt: authAttempt,
    }));

    const capabilities = {
      ...DENIED_INSTANCE_CAPABILITIES,
      can_manage_instance: true,
      is_instance_owner: true,
    };
    render(
      <StrictMode>
        <InstanceAuthorizationContext.Provider
          value={{ remote: false, instanceKind: 'personal', instanceRole: 'owner', capabilities }}
        >
          <MemoryRouter initialEntries={['/settings/remote-access']}>
            <Routes>
              <Route path="/settings/remote-access" element={<DevicesPage />} />
            </Routes>
          </MemoryRouter>
        </InstanceAuthorizationContext.Provider>
      </StrictMode>,
    );

    // Already open while locked with no attempt yet.
    expect(await screen.findByText(zh.devices.reach.held.lockedLead)).toBeTruthy();

    // User triggers unlock externally (tray / notification) and returns to the page.
    authAttempt = { state: 'running', started_at: '2026-12-23T00:02:00Z' };
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'hidden' });
    act(() => {
      document.dispatchEvent(new Event('visibilitychange'));
    });
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });
    act(() => {
      document.dispatchEvent(new Event('visibilitychange'));
    });

    expect(await screen.findByText(zh.devices.reach.held.unlockingLead)).toBeTruthy();
  });

  // A lost tunnel token reference reads as not paired; the damaged card still comes first.
  it.each([true, false])('renders verbatim damaged copy on Devices card and navigates to Connection #rebind (paired=%s)', async (paired) => {
    vi.spyOn(devicesApi, 'status').mockResolvedValue({
      ok: true,
      enabled: true,
      paired,
      running: false,
      pid_state: 'none',
      public_url: `https://${HOST}`,
    } as never);
    vi.spyOn(devicesApi, 'health').mockResolvedValue({
      state: 'needs_reentry',
      affected_platforms: [],
      remote_access: 'needs_reentry',
    });

    mountDevices();
    expect(await screen.findByText(zh.devices.reach.held.statusDamaged)).toBeTruthy();
    expect(screen.getByText(zh.devices.reach.held.damagedLead)).toBeTruthy();
    expect(screen.getByText(zh.devices.reach.held.damagedBody)).toBeTruthy();
    expect(screen.queryByText(/这不是钥匙串锁着/)).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: zh.devices.reach.held.damagedAction }));
    await waitFor(() => expect(screen.getByTestId('loc').textContent).toBe('/settings/remote-access/connection#rebind'));
  });

  it.each([false, true] as const)(
    'runs Connection damaged-reset flow in-UI (has_synced_health_data=%s)',
    async (hasSyncedHealthData) => {
      await i18n.changeLanguage('en');
      vi.spyOn(devicesApi, 'interfaces').mockResolvedValue([]);
      vi.spyOn(devicesApi, 'connection').mockResolvedValue({
        settings: {
          transport_protocol: 'auto',
          auto_recovery: true,
          optimization_profile: 'balanced',
          edge_ip_version: 'auto',
          edge_bind_address: '',
        },
        interfaces: [],
        direct: 'off',
      });
      vi.spyOn(devicesApi, 'status').mockResolvedValue({
        ok: true,
        enabled: true,
        paired: true,
        running: false,
        pid_state: 'none',
        public_url: `https://${HOST}`,
      } as never);
      vi.spyOn(devicesApi, 'rebind').mockResolvedValue({ state: 'damaged' });
      const previewSpy = vi.spyOn(devicesApi, 'previewDamagedReset').mockResolvedValue({
        confirmationId: 'conf_dmg_1',
        hasSyncedHealthData,
      });
      const commitSpy = vi.spyOn(devicesApi, 'damagedReset').mockResolvedValue('unpaired');

      mountConnection();

      expect(await screen.findByText(said(en.devices.rebind.damagedReason))).toBeTruthy();
      expect(screen.getByText(said(en.devices.rebind.damagedBeforeAction))).toBeTruthy();
      // Plain Bind again and Change domain must be hidden.
      expect(screen.queryByRole('button', { name: en.devices.rebind.action })).toBeNull();
      expect(screen.queryByRole('button', { name: en.devices.connection.changeDomain })).toBeNull();

      fireEvent.click(screen.getByRole('button', { name: en.devices.rebind.asNewAction }));
      await waitFor(() => expect(previewSpy).toHaveBeenCalledTimes(1));

      expect(await screen.findByText(said(en.devices.rebind.asNew.damagedLead))).toBeTruthy();
      if (hasSyncedHealthData) {
        expect(screen.getByText(said(en.devices.unbind.lostHealthDamaged))).toBeTruthy();
      } else {
        expect(screen.queryByText(said(en.devices.unbind.lostHealthDamaged))).toBeNull();
      }

      fireEvent.click(screen.getByRole('button', { name: en.devices.rebind.asNew.localAction }));
      await waitFor(() => expect(commitSpy).toHaveBeenCalledWith('conf_dmg_1'));

      expect(await screen.findByText(en.devices.rebind.resetDoneTitle)).toBeTruthy();
      expect(screen.getByRole('button', { name: en.devices.rebind.toDevices })).toBeTruthy();
    },
  );

  it('includes open-mailbox consequences in damaged-reset confirmation when letters is on and a mailbox is open', async () => {
    await i18n.changeLanguage('en');
    vi.spyOn(devicesApi, 'interfaces').mockResolvedValue([]);
    vi.spyOn(devicesApi, 'connection').mockResolvedValue({
      settings: {
        transport_protocol: 'auto',
        auto_recovery: true,
        optimization_profile: 'balanced',
        edge_ip_version: 'auto',
        edge_bind_address: '',
      },
      interfaces: [],
      direct: 'off',
    });
    vi.spyOn(devicesApi, 'status').mockResolvedValue({
      ok: true,
      enabled: true,
      paired: true,
      running: false,
      pid_state: 'none',
      public_url: `https://${HOST}`,
    } as never);
    vi.spyOn(devicesApi, 'rebind').mockResolvedValue({ state: 'damaged' });
    vi.spyOn(devicesApi, 'previewDamagedReset').mockResolvedValue({
      confirmationId: 'conf_dmg_mail',
      hasSyncedHealthData: false,
    });
    const listMailboxes = vi.spyOn(defaultPartnerMailboxClient, 'listMailboxes').mockResolvedValue({
      available: true,
      avibe: 'studio',
      bots: [{
        bot: 'main',
        open: true,
        names: [{ name: 'helper', note: '', writes_from: true, since: '2026-12-24T00:00:00Z', closed_at: null, back_until: null, returns: false }],
      }],
    });

    mountConnection(true);
    fireEvent.click(await screen.findByRole('button', { name: en.devices.rebind.asNewAction }));

    expect(await screen.findByText(said(en.devices.rebind.asNew.damagedLead))).toBeTruthy();
    expect(listMailboxes).toHaveBeenCalledTimes(1);
    expect(screen.getByText(said(en.devices.unbind.lostLetters))).toBeTruthy();
  });

  it('surfaces a recent completed tray-unlock failure on arrival and ignores stale historical failures', async () => {
    const now = Date.now();
    vi.spyOn(devicesApi, 'status').mockResolvedValue({
      ok: true,
      enabled: true,
      paired: true,
      running: false,
      pid_state: 'none',
      public_url: `https://${HOST}`,
    } as never);
    vi.spyOn(devicesApi, 'health').mockResolvedValue({
      state: 'needs_mac_approval',
      affected_platforms: [],
      remote_access: 'needs_mac_approval',
      remote_access_since: new Date(now - 60_000).toISOString(),
    });
    const authSpy = vi.spyOn(devicesApi, 'avaultAuthorization').mockResolvedValue({
      ok: true,
      required: true,
      detected_at: new Date(now - 60_000).toISOString(),
      attempt: {
        state: 'failed',
        reason: 'avault_upgrade_required',
        started_at: new Date(now - 5_000).toISOString(),
        finished_at: new Date(now - 2_000).toISOString(),
      },
    });

    mountDevices();
    expect(await screen.findByText(zh.devices.reach.held.failedLead)).toBeTruthy();
    expect(
      screen.getByText(
        new RegExp(zh.devices.reach.held.failureReason.avault_upgrade_required.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')),
      ),
    ).toBeTruthy();
    expect(screen.getByRole('button', { name: zh.devices.reach.held.tryAgain })).toBeTruthy();

    cleanup();
    authSpy.mockResolvedValue({
      ok: true,
      required: true,
      detected_at: new Date(now - 60_000).toISOString(),
      attempt: {
        state: 'failed',
        reason: 'avault_missing',
        started_at: new Date(now - 10 * 60_000 - 5_000).toISOString(),
        finished_at: new Date(now - 10 * 60_000).toISOString(),
      },
    });

    mountDevices();
    expect(await screen.findByText(zh.devices.reach.held.lockedLead)).toBeTruthy();
    expect(screen.queryByText(zh.devices.reach.held.failedLead)).toBeNull();
    expect(
      screen.queryByText(
        new RegExp(zh.devices.reach.held.failureReason.avault_missing.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')),
      ),
    ).toBeNull();
  });
});
