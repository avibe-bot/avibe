/** @vitest-environment jsdom */
// Refused binding (`binding_rejected`) local presentation on `/settings/remote-access` and
// `/settings/remote-access/connection`. Protects the single truthful local result once every
// tracked connector slot is confirmed stopped (`connector_presence === 'stopped'`), keeps the off
// switch and avoids "not connected" claims while any active or secondary connector is running,
// unknown, or unconfirmed, and never calls `/api/remote-access/rebind` from remote browsers.
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { InstanceAuthorizationContext, type InstanceAuthorizationState } from '@/context/InstanceAuthorizationContext';
import { DENIED_INSTANCE_CAPABILITIES } from '@/lib/sessionInfo';
import i18n from '../../i18n';
import en from '../../i18n/en.json';
import zh from '../../i18n/zh.json';
import { TunnelDetails } from '../remoteAccess/TunnelDetails';
import { DevicesApiError, devicesApi } from './api';
import { ConnectionPage } from './ConnectionPage';
import { DevicesPage } from './DevicesPage';
import { said } from './testText';

const toastMock = vi.hoisted(() => ({ showToast: vi.fn() }));
vi.mock('@/context/ToastContext', () => ({ useToast: () => toastMock }));

const HOST = 'max-app.avibe.bot';
const OWNER_CAPABILITIES = { ...DENIED_INSTANCE_CAPABILITIES, can_manage_instance: true, is_instance_owner: true };
const LOCAL_OWNER: InstanceAuthorizationState = {
  remote: false,
  instanceKind: 'personal',
  instanceRole: 'owner',
  capabilities: OWNER_CAPABILITIES,
};
const REMOTE_OWNER: InstanceAuthorizationState = {
  remote: true,
  instanceKind: 'personal',
  instanceRole: 'owner',
  capabilities: OWNER_CAPABILITIES,
};

function LocationProbe() {
  const { pathname, hash } = useLocation();
  return <div data-testid="loc">{`${pathname}${hash}`}</div>;
}

function mountDevices(auth: InstanceAuthorizationState = LOCAL_OWNER) {
  return render(
    <InstanceAuthorizationContext.Provider value={auth}>
      <MemoryRouter initialEntries={['/settings/remote-access']}>
        <Routes>
          <Route path="/settings/remote-access" element={<DevicesPage />} />
          <Route path="/settings/remote-access/connection" element={<LocationProbe />} />
        </Routes>
      </MemoryRouter>
    </InstanceAuthorizationContext.Provider>,
  );
}

function mountConnection(auth: InstanceAuthorizationState = LOCAL_OWNER) {
  return render(
    <InstanceAuthorizationContext.Provider value={auth}>
      <MemoryRouter initialEntries={['/settings/remote-access/connection']}>
        <Routes>
          <Route path="/settings/remote-access/connection" element={<ConnectionPage />} />
          <Route path="/settings/remote-access" element={<LocationProbe />} />
        </Routes>
      </MemoryRouter>
    </InstanceAuthorizationContext.Provider>,
  );
}

const HEALTHY_QUALITY = () => ({
  schema_version: 2 as const,
  state: 'healthy' as const,
  grade: 'good' as const,
  sampled_at: new Date().toISOString(),
  protocol: 'quic' as const,
  transport: { configured: 'auto' as const, effective: 'quic' as const },
  connector_count: 1,
  ha_connections: 4,
  rtt_ms: { min: 15, median: 22, max: 35 },
  baseline_median_rtt_ms: 20,
  edge_locations: ['SIN'],
  window_seconds: 60,
  request_errors_per_minute: 0,
  packet_loss_per_minute: 0,
  recovery: {
    state: 'idle' as const,
    last_attempt_at: null,
    last_trigger: null,
    last_result: null,
    next_attempt_at: null,
    attempt_count_window: 0,
  },
});

const SNAPSHOT = {
  devices: [
    {
      id: 'host',
      group: 'mine' as const,
      kind: 'host' as const,
      name: 'MacBook',
      client: { kind: 'runtime' as const },
      self: true,
      functions: [{ kind: 'computerUse' as const, status: 'ready' as const }],
    },
  ],
  unlinkedHealth: [],
  signedOut: [],
  bulk: null,
  deviceClearAction: null,
};

describe('Refused binding local presentation', () => {
  const originalExecCommand = document.execCommand;
  const originalClipboard = navigator.clipboard;

  beforeEach(async () => {
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: { writeText: vi.fn().mockResolvedValue(undefined) },
    });
    document.execCommand = vi.fn(() => true);
    await i18n.changeLanguage('zh');
    vi.spyOn(devicesApi, 'devices').mockResolvedValue(SNAPSHOT);
    vi.spyOn(devicesApi, 'activity').mockResolvedValue({ items: [], nextCursor: null });
    vi.spyOn(devicesApi, 'address').mockResolvedValue(null);
    vi.spyOn(devicesApi, 'remoteCredentialsDamaged').mockResolvedValue(false);
    vi.spyOn(devicesApi, 'rebindOffered').mockResolvedValue(true);
    vi.spyOn(devicesApi, 'interfaces').mockResolvedValue([]);
    vi.spyOn(devicesApi, 'connection').mockResolvedValue({
      settings: {
        transport_protocol: 'auto',
        auto_recovery: true,
        optimization_profile: 'balanced',
        edge_ip_version: '4',
        edge_bind_address: '',
      },
      interfaces: [],
      direct: 'off',
    });
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: originalClipboard,
    });
    document.execCommand = originalExecCommand;
  });

  it.each([
    ['zh', zh.devices.reach.refused, zh.devices.rebind.action],
    ['en', en.devices.reach.refused, en.devices.rebind.action],
  ] as const)(
    'shows one truthful refused card in %s without toggle/copy/open once the connector has stopped',
    async (lang, expectedCopy, expectedButton) => {
      await i18n.changeLanguage(lang);
      vi.spyOn(devicesApi, 'status').mockResolvedValue({
        ok: true,
        enabled: true,
        paired: true,
        running: false,
        pid_state: 'none',
        connector_presence: 'stopped',
        public_url: `https://${HOST}`,
      } as never);
      vi.spyOn(devicesApi, 'rebind').mockResolvedValue({
        state: 'ready',
        rejected: true,
        tunnelRunning: false,
      });

      mountDevices(LOCAL_OWNER);

      expect(await screen.findByText(said(expectedCopy))).toBeTruthy();
      expect(screen.getByText(HOST)).toBeTruthy();
      expect(screen.queryByRole('switch')).toBeNull();
      expect(screen.queryByRole('button', { name: i18n.t('devices.reach.copyAddress') })).toBeNull();
      expect(screen.queryByRole('button', { name: i18n.t('devices.reach.openAddress') })).toBeNull();
      expect(screen.queryByText(i18n.t('devices.reach.good'))).toBeNull();
      expect(screen.queryByText(i18n.t('devices.reach.paused'))).toBeNull();
      expect(screen.queryByText(i18n.t('devices.reach.down'))).toBeNull();
      expect(screen.queryByText(i18n.t('devices.list.add'))).toBeNull();

      fireEvent.click(screen.getByRole('button', { name: expectedButton }));
      await waitFor(() => {
        expect(screen.getByTestId('loc').textContent).toBe('/settings/remote-access/connection#rebind');
      });
    },
  );

  it('keeps the switch and ordinary running view while refused AND still running, then switches to the refused card once stopped', async () => {
    let running = true;
    vi.spyOn(devicesApi, 'status').mockImplementation(async () => ({
      ok: true,
      enabled: true,
      paired: true,
      running,
      pid_state: running ? 'cloudflared' : 'none',
      connector_presence: running ? 'running' : 'stopped',
      public_url: `https://${HOST}`,
      ...(running ? { tunnel_quality: HEALTHY_QUALITY() } : {}),
    } as never));
    vi.spyOn(devicesApi, 'rebind').mockImplementation(async () => ({
      state: 'ready',
      rejected: true,
      tunnelRunning: running,
    }));

    mountDevices(LOCAL_OWNER);

    // While the connector is still running, never claim "not connected" or hide the off switch.
    expect(await screen.findByRole('switch')).toBeTruthy();
    expect(screen.queryByText(said(zh.devices.reach.refused))).toBeNull();

    // Once the connector stops, the same page transitions to the single refused card by itself.
    running = false;
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'hidden' });
    document.dispatchEvent(new Event('visibilitychange'));
    vi.spyOn(document, 'hasFocus').mockReturnValue(true);
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });
    document.dispatchEvent(new Event('visibilitychange'));

    expect(await screen.findByText(said(zh.devices.reach.refused))).toBeTruthy();
    expect(screen.queryByRole('switch')).toBeNull();
  });

  it('keeps the off switch ON and avoids "not connected" when running=false but a secondary connector is alive, unknown, or unconfirmed, then switches once connector_presence is stopped', async () => {
    let presence: 'running' | 'unknown' | 'stopped' | 'newer' | undefined = 'running';
    vi.spyOn(devicesApi, 'status').mockImplementation(async () => ({
      ok: true,
      enabled: true,
      paired: true,
      running: false,
      pid_state: 'dead',
      ...(presence !== undefined ? { connector_presence: presence } : {}),
      public_url: `https://${HOST}`,
    } as never));
    vi.spyOn(devicesApi, 'rebind').mockResolvedValue({ state: 'ready', rejected: true, tunnelRunning: false });

    // 1. Secondary alive (`connector_presence: 'running'` while active PID is dead / running: false).
    mountDevices(LOCAL_OWNER);
    const liveSwitch = await screen.findByRole('switch');
    expect(liveSwitch.getAttribute('aria-checked')).toBe('true');
    expect(screen.queryByText(said(zh.devices.reach.refused))).toBeNull();
    expect(screen.queryByText(zh.devices.reach.paused)).toBeNull();
    expect(screen.queryByText(zh.devices.reach.down)).toBeNull();

    // 2. Secondary unknown (`connector_presence: 'unknown'`).
    presence = 'unknown';
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'hidden' });
    document.dispatchEvent(new Event('visibilitychange'));
    vi.spyOn(document, 'hasFocus').mockReturnValue(true);
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });
    document.dispatchEvent(new Event('visibilitychange'));
    await waitFor(() => expect(devicesApi.status).toHaveBeenCalledTimes(2));
    expect(screen.getByRole('switch').getAttribute('aria-checked')).toBe('true');
    expect(screen.queryByText(said(zh.devices.reach.refused))).toBeNull();
    expect(screen.queryByText(zh.devices.reach.down)).toBeNull();

    // 3. Missing or newer/unreadable `connector_presence` does NOT confirm stopped (mounted fresh per value).
    cleanup();
    for (const unconfirmed of [undefined, 'newer'] as const) {
      presence = unconfirmed;
      mountDevices(LOCAL_OWNER);
      const sw = await screen.findByRole('switch');
      expect(sw.getAttribute('aria-checked')).toBe('true');
      expect(screen.queryByText(said(zh.devices.reach.refused))).toBeNull();
      cleanup();
    }

    // 4. Once every slot is confirmed stopped (`connector_presence: 'stopped'`), the refused card takes over.
    presence = 'running';
    mountDevices(LOCAL_OWNER);
    expect((await screen.findByRole('switch')).getAttribute('aria-checked')).toBe('true');
    presence = 'stopped';
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'hidden' });
    document.dispatchEvent(new Event('visibilitychange'));
    vi.spyOn(document, 'hasFocus').mockReturnValue(true);
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });
    document.dispatchEvent(new Event('visibilitychange'));
    expect(await screen.findByText(said(zh.devices.reach.refused))).toBeTruthy();
    expect(screen.queryByRole('switch')).toBeNull();
    cleanup();

    // ConnectionPage: secondary alive/unknown/missing never shows 未连接 or 可用; shows 未知 until confirmed stopped.
    for (const state of ['running', 'unknown', undefined, 'newer'] as const) {
      presence = state;
      mountConnection(LOCAL_OWNER);
      expect(await screen.findByText(zh.devices.connection.stateUnknown)).toBeTruthy();
      expect(screen.queryByText('未连接')).toBeNull();
      expect(screen.queryByText(zh.devices.connection.available)).toBeNull();
      cleanup();
    }

    presence = 'stopped';
    mountConnection(LOCAL_OWNER);
    expect(await screen.findByText('未连接')).toBeTruthy();
    expect(screen.queryByText(zh.devices.connection.available)).toBeNull();
  });

  it('does not claim remote access closed when a remote Stop fails while a secondary connector is still running', async () => {
    vi.spyOn(devicesApi, 'stop').mockResolvedValue({ ok: false });
    vi.spyOn(devicesApi, 'status').mockResolvedValue({
      ok: true,
      enabled: true,
      paired: true,
      running: false,
      pid_state: 'dead',
      connector_presence: 'running',
      public_url: `https://${HOST}`,
    } as never);

    mountDevices(REMOTE_OWNER);
    const sw = await screen.findByRole('switch');
    expect(sw.getAttribute('aria-checked')).toBe('true');
    fireEvent.click(sw);

    expect(await screen.findByText(said(zh.devices.problem.failed))).toBeTruthy();
    expect(screen.queryByText(said(zh.devices.problem.closedFromAfar))).toBeNull();
    expect(screen.queryByText(said(zh.devices.problem.offFromAfar))).toBeNull();
  });

  it('follows a transient connector_presence=unknown back to paused without waiting for the 30 s refresh timer', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      vi.spyOn(devicesApi, 'rebind').mockResolvedValue({ state: 'ready' });
      const statusSpy = vi.spyOn(devicesApi, 'status')
        .mockResolvedValueOnce({
          ok: true,
          enabled: true,
          paired: true,
          running: false,
          pid_state: 'none',
          connector_presence: 'unknown',
          public_url: `https://${HOST}`,
        } as never)
        .mockResolvedValue({
          ok: true,
          enabled: true,
          paired: true,
          running: false,
          pid_state: 'none',
          connector_presence: 'stopped',
          public_url: `https://${HOST}`,
        } as never);

      mountDevices(LOCAL_OWNER);
      expect((await screen.findByRole('switch')).getAttribute('aria-checked')).toBe('true');

      await act(async () => {
        await vi.advanceTimersByTimeAsync(2_100);
      });
      await waitFor(() => {
        expect(statusSpy).toHaveBeenCalledTimes(2);
        expect(screen.getByText(zh.devices.reach.paused)).toBeTruthy();
      });
      expect(screen.getByRole('switch').getAttribute('aria-checked')).toBe('false');
    } finally {
      vi.useRealTimers();
    }
  });

  it('keeps off control ON and avoids "not connected" on non-refused status and TunnelDetails when a secondary connector is alive or unknown', async () => {
    vi.spyOn(devicesApi, 'rebind').mockResolvedValue({ state: 'ready' });
    const secondaryStatus = {
      ok: true,
      enabled: true,
      paired: true,
      running: false,
      pid_state: 'dead',
      connector_presence: 'running' as const,
      public_url: `https://${HOST}`,
    };
    vi.spyOn(devicesApi, 'status').mockResolvedValue(secondaryStatus as never);

    mountDevices(LOCAL_OWNER);
    const sw = await screen.findByRole('switch');
    expect(sw.getAttribute('aria-checked')).toBe('true');
    expect(screen.queryByText(zh.devices.reach.paused)).toBeNull();
    expect(screen.queryByText(zh.devices.reach.down)).toBeNull();
    cleanup();

    mountConnection(LOCAL_OWNER);
    expect(await screen.findByText(zh.devices.connection.stateUnknown)).toBeTruthy();
    expect(screen.queryByText('未连接')).toBeNull();
    cleanup();

    render(<TunnelDetails status={secondaryStatus as never} diagnostics={null} now={Date.now()} />);
    expect(screen.getByText(zh.devices.reach.tunnelUnknown)).toBeTruthy();
    expect(screen.queryByText(zh.devices.connection.noNetworkPath)).toBeNull();
  });

  it('does not show the refused card when binding is refused but connector pid_state is unknown', async () => {
    vi.spyOn(devicesApi, 'status').mockResolvedValue({
      ok: true,
      enabled: true,
      paired: true,
      running: false,
      pid_state: 'unknown',
      connector_presence: 'unknown',
      public_url: `https://${HOST}`,
    } as never);
    vi.spyOn(devicesApi, 'rebind').mockResolvedValue({ state: 'ready', rejected: true });

    mountDevices(LOCAL_OWNER);

    expect(await screen.findByRole('switch')).toBeTruthy();
    expect(screen.queryByText(said(zh.devices.reach.refused))).toBeNull();
  });

  it('does not call /api/remote-access/rebind or show the local-only refused card for a remote viewer', async () => {
    vi.spyOn(devicesApi, 'status').mockResolvedValue({
      ok: true,
      enabled: true,
      paired: true,
      running: false,
      pid_state: 'none',
      connector_presence: 'stopped',
      public_url: `https://${HOST}`,
    } as never);
    const rebindSpy = vi.spyOn(devicesApi, 'rebind').mockResolvedValue({ state: 'ready', rejected: true, tunnelRunning: false });

    mountDevices(REMOTE_OWNER);

    expect(await screen.findByText(HOST)).toBeTruthy();
    expect(rebindSpy).not.toHaveBeenCalled();
    expect(screen.queryByText(said(zh.devices.reach.refused))).toBeNull();
  });

  it('keeps the refused card on a transient 500 from GET /api/remote-access/rebind, while clearing on 403 direct_loopback_required', async () => {
    vi.spyOn(devicesApi, 'status').mockResolvedValue({
      ok: true,
      enabled: true,
      paired: true,
      running: false,
      pid_state: 'none',
      connector_presence: 'stopped',
      public_url: `https://${HOST}`,
    } as never);
    let mode: 'rejected' | 'error500' | 'error403' = 'rejected';
    vi.spyOn(devicesApi, 'rebind').mockImplementation(async () => {
      if (mode === 'rejected') return { state: 'ready', rejected: true, tunnelRunning: false };
      if (mode === 'error500') throw new DevicesApiError(500, 'http_500', {});
      throw new DevicesApiError(403, 'direct_loopback_required', {});
    });

    mountDevices(LOCAL_OWNER);
    expect(await screen.findByText(said(zh.devices.reach.refused))).toBeTruthy();

    // A transient 500 must NOT flip the refused card back to paused + switch.
    mode = 'error500';
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'hidden' });
    document.dispatchEvent(new Event('visibilitychange'));
    vi.spyOn(document, 'hasFocus').mockReturnValue(true);
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });
    document.dispatchEvent(new Event('visibilitychange'));
    await waitFor(() => expect(devicesApi.rebind).toHaveBeenCalledTimes(2));
    expect(screen.getByText(said(zh.devices.reach.refused))).toBeTruthy();
    expect(screen.queryByRole('switch')).toBeNull();

    // A known refusal (403 direct_loopback_required) clears the local-only refused state.
    mode = 'error403';
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'hidden' });
    document.dispatchEvent(new Event('visibilitychange'));
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });
    document.dispatchEvent(new Event('visibilitychange'));
    await waitFor(() => {
      expect(screen.getByRole('switch')).toBeTruthy();
    });
    expect(screen.queryByText(said(zh.devices.reach.refused))).toBeNull();
  });

  it('shows literal 未连接 on ConnectionPage top tunnel badge only when refused AND stopped, keeping 可用 while still running', async () => {
    vi.spyOn(devicesApi, 'status').mockResolvedValue({
      ok: true,
      enabled: true,
      paired: true,
      running: true,
      pid_state: 'cloudflared',
      public_url: `https://${HOST}`,
      tunnel_quality: HEALTHY_QUALITY(),
    } as never);
    vi.spyOn(devicesApi, 'rebind').mockResolvedValue({
      state: 'ready',
      rejected: true,
      tunnelRunning: true,
    });

    mountConnection(LOCAL_OWNER);

    expect(await screen.findByText(zh.devices.connection.available)).toBeTruthy();
    expect(screen.queryByText('未连接')).toBeNull();
    expect(screen.getByText(said(zh.devices.rebind.rejectedTunnelRunning))).toBeTruthy();
    cleanup();

    vi.spyOn(devicesApi, 'status').mockResolvedValue({
      ok: true,
      enabled: true,
      paired: true,
      running: false,
      pid_state: 'none',
      connector_presence: 'stopped',
      public_url: `https://${HOST}`,
    } as never);
    vi.spyOn(devicesApi, 'rebind').mockResolvedValue({
      state: 'ready',
      rejected: true,
      tunnelRunning: false,
    });

    mountConnection(LOCAL_OWNER);

    expect(await screen.findByText('未连接')).toBeTruthy();
    expect(screen.queryByText(zh.devices.connection.available)).toBeNull();
    expect(screen.queryByText(zh.devices.reach.connecting)).toBeNull();
  });

  it('keeps the refused result on Devices and Connection while stopped in asNewOffered or busy, and lets damaged win over refused', async () => {
    vi.spyOn(devicesApi, 'status').mockResolvedValue({
      ok: true,
      enabled: true,
      paired: true,
      running: false,
      pid_state: 'none',
      connector_presence: 'stopped',
      public_url: `https://${HOST}`,
    } as never);
    vi.spyOn(devicesApi, 'rebind').mockResolvedValue({
      state: 'asNewOffered',
      reason: 'predecessor_unrecoverable',
      rejected: true,
    });

    mountDevices(LOCAL_OWNER);
    expect(await screen.findByText(said(zh.devices.reach.refused))).toBeTruthy();
    expect(screen.queryByRole('switch')).toBeNull();
    cleanup();

    vi.spyOn(devicesApi, 'rebind').mockResolvedValue({ state: 'busy', rejected: true });
    mountDevices(LOCAL_OWNER);
    expect(await screen.findByText(said(zh.devices.reach.refused))).toBeTruthy();
    cleanup();

    mountConnection(LOCAL_OWNER);
    expect(await screen.findByText('未连接')).toBeTruthy();
    expect(screen.queryByText(zh.devices.connection.available)).toBeNull();
    cleanup();

    // Damaged credentials take precedence over a prior refused verdict.
    vi.spyOn(devicesApi, 'remoteCredentialsDamaged').mockResolvedValue(true);
    vi.spyOn(devicesApi, 'rebind').mockResolvedValue({ state: 'ready', rejected: true });
    mountDevices(LOCAL_OWNER);
    expect(await screen.findByText(zh.devices.reach.held.statusDamaged)).toBeTruthy();
    expect(screen.queryByText(said(zh.devices.reach.refused))).toBeNull();
  });
});
