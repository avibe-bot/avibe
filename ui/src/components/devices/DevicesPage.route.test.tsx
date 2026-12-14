/** @vitest-environment jsdom */

import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { InstanceAuthorizationContext } from '@/context/InstanceAuthorizationContext';
import { beginRequestVia, noteRequestVia, setLiveStreamVia } from '@/lib/liveStreamVia';
import type { DirectMeasurement, MeasureLeg } from '@/lib/nativeDirectMeasure';
import { DENIED_INSTANCE_CAPABILITIES } from '@/lib/sessionInfo';
import i18n from '../../i18n';
import { devicesApi } from './api';
import { DevicesPage } from './DevicesPage';
import { DevicesPageView } from './DevicesPageView';
import type { Device, Reach } from './types';
import type { DevicesSnapshot } from './wire';

// ui/design: settings/devices-route/*
const toasts = vi.hoisted(() => ({ show: vi.fn() }));
vi.mock('@/context/ToastContext', () => ({ useToast: () => ({ showToast: toasts.show }) }));

const host = 'max-app.avibe.bot';
const account = 'max@example.test';

const macbook: Device = {
  id: 'host', group: 'mine', kind: 'host', name: 'Max 的 MacBook Pro', client: { kind: 'runtime' },
  functions: [{ kind: 'computerUse', status: 'ready' }],
};
const iphone: Device = {
  id: 'iphone', group: 'mine', kind: 'iphone', name: 'iPhone 15 Pro', account, client: { kind: 'app', version: '3.2.8', platform: 'iOS 26.1' },
  self: true, functions: [{ kind: 'notifications', on: true, canChange: true }],
};
const chrome: Device = {
  id: 'chrome', group: 'mine', kind: 'browser', name: 'Chrome · macOS', account, client: { kind: 'browser' },
  self: true, functions: [],
};

const snapshot = (devices: Device[]): DevicesSnapshot => ({
  devices, unlinkedHealth: [], signedOut: [], bulk: null, deviceClearAction: null,
});

const pairedStatus = (overrides: Record<string, unknown> = {}) => ({
  ok: true,
  enabled: true,
  paired: true,
  running: true,
  public_url: `https://${host}`,
  direct: { enabled: true, state: 'running' },
  tunnel_quality: {
    schema_version: 2,
    state: 'healthy',
    grade: 'good',
    sampled_at: new Date().toISOString(),
    protocol: 'quic',
    connector_count: 1,
    ha_connections: 4,
    rtt_ms: { min: 220, median: 258, max: 310 },
    baseline_median_rtt_ms: 240,
    edge_locations: [],
    window_seconds: 60,
    request_errors_per_minute: 0,
    packet_loss_per_minute: 0,
    recovery: { state: 'idle', last_attempt_at: null, next_attempt_at: null },
  },
  ...overrides,
});

type NativeDirectPayload = {
  preferred: 'direct' | 'tunnel';
  sequence: number;
  closure: number;
  path: 'ipv4' | 'ipv6' | 'relay' | null;
  path_scope?: 'local' | 'global' | null;
  rtt_ms?: number | null;
};

type RawMeasureAnswer = {
  basis: 'warm-https-health';
  measuredAt: number;
  samples: number;
  current: MeasureLeg | null;
  tunnel: MeasureLeg | null;
};

function installNativeBridge(opts: {
  status: NativeDirectPayload;
  measure?: () => Promise<unknown>;
  platform?: 'ios' | 'desktop';
  directMeasure?: number;
}) {
  const measureSpy = vi.fn(opts.measure ?? (async () => ({
    basis: 'warm-https-health',
    measuredAt: Date.now(),
    samples: 5,
    current: { kind: 'ipv4', scope: 'local', relayRegion: null, ok: 5, medianMs: 7, maxMs: 12, error: null },
    tunnel: { kind: 'tunnel', scope: null, relayRegion: null, ok: 5, medianMs: 214, maxMs: 268, error: null },
  } satisfies RawMeasureAnswer)));
  const statusSpy = vi.fn(async () => opts.status);
  const capabilities: Record<string, number> = { direct: 3 };
  if (opts.directMeasure !== 0) capabilities.directMeasure = opts.directMeasure ?? 1;
  Object.defineProperty(window, 'avibeNative', {
    configurable: true,
    value: {
      contract: 1,
      platform: opts.platform ?? 'ios',
      shellVersion: '3.2.13',
      capabilities,
      call: (method: string) => {
        if (method === 'direct.status') return statusSpy();
        if (method === 'direct.measure') return measureSpy();
        return Promise.resolve(null);
      },
      on: () => () => undefined,
    },
  });
  return { measureSpy, statusSpy };
}

function setPageViaBoth(via: 'direct' | 'other' | null) {
  setLiveStreamVia(via);
  if (via !== null) noteRequestVia(beginRequestVia(), via);
}

function mountDevices(who: 'owner' | 'operate' | 'member' = 'owner') {
  const owner = who === 'owner';
  const capabilities = {
    ...DENIED_INSTANCE_CAPABILITIES,
    can_manage_instance: who !== 'member',
    is_instance_owner: owner,
  };
  return render(
    <InstanceAuthorizationContext.Provider
      value={{ remote: true, instanceKind: 'personal', instanceRole: owner ? 'owner' : 'member', capabilities }}
    >
      <MemoryRouter initialEntries={['/settings/remote-access']}>
        <Routes>
          <Route path="/settings/remote-access" element={<DevicesPage />} />
        </Routes>
      </MemoryRouter>
    </InstanceAuthorizationContext.Provider>,
  );
}

describe('DevicesPage · this device route & in-place speed test', () => {
  beforeEach(async () => {
    await i18n.changeLanguage('zh');
    delete (window as { avibeNative?: unknown }).avibeNative;
    setLiveStreamVia(null);
    vi.spyOn(devicesApi, 'devices').mockResolvedValue(snapshot([macbook, iphone]));
    vi.spyOn(devicesApi, 'status').mockResolvedValue(pairedStatus() as never);
    vi.spyOn(devicesApi, 'activity').mockResolvedValue({ items: [], nextCursor: null });
    vi.spyOn(devicesApi, 'rebindOffered').mockResolvedValue(false);
    vi.spyOn(devicesApi, 'address').mockResolvedValue(null);
  });

  afterEach(() => {
    cleanup();
    vi.useRealTimers();
    vi.restoreAllMocks();
    delete (window as { avibeNative?: unknown }).avibeNative;
    setLiveStreamVia(null);
  });

  it('lan state: shows LAN direct + tunnel comparison on one scale, removes tunnel ms from line 1, and reconciles this-device row', async () => {
    setPageViaBoth('direct');
    const { measureSpy } = installNativeBridge({
      status: { preferred: 'direct', sequence: 1, closure: 0, path: 'ipv4', path_scope: 'local', rtt_ms: 6 },
    });

    mountDevices('owner');

    const phoneBand = await screen.findByTestId('this-device-route-phone');
    const desktopBand = screen.getByTestId('this-device-route-desktop');
    await waitFor(() => {
      expect(phoneBand.textContent).toContain('局域网直连');
      expect(phoneBand.textContent).toContain('IPv4');
      expect(phoneBand.textContent).toContain('使用中');
      expect(phoneBand.textContent).toContain('7 ms');
      expect(phoneBand.textContent).toContain('中位 7 ms · 最慢 12 ms');
      expect(phoneBand.textContent).toContain('Cloudflare 隧道');
      expect(phoneBand.textContent).toContain('214 ms');
      expect(phoneBand.textContent).toContain('中位 214 ms · 最慢 268 ms');
    });
    expect(desktopBand.textContent).toContain('本设备 · 中位 7 ms · 最慢 12 ms');
    expect(desktopBand.textContent).toContain('中位 214 ms · 最慢 268 ms');
    // Computer's tunnel ms (258 ms) and 直连已开启 are off the first line in direct states.
    expect(document.body.textContent).not.toContain('258 ms');
    expect(document.body.textContent).not.toContain('直连已开启');
    expect(measureSpy).toHaveBeenCalledTimes(1);
  });

  it('punched state: shows IPv6 punched direct with its measured timing', async () => {
    setPageViaBoth('direct');
    installNativeBridge({
      status: { preferred: 'direct', sequence: 1, closure: 0, path: 'ipv6', path_scope: 'global', rtt_ms: 38 },
      measure: async () => ({
        basis: 'warm-https-health',
        measuredAt: Date.now(),
        samples: 5,
        current: { kind: 'ipv6', scope: 'global', relayRegion: null, ok: 5, medianMs: 41, maxMs: 57, error: null },
        tunnel: { kind: 'tunnel', scope: null, relayRegion: null, ok: 5, medianMs: 214, maxMs: 268, error: null },
      }),
    });

    mountDevices('owner');

    const phoneBand = await screen.findByTestId('this-device-route-phone');
    await waitFor(() => {
      expect(phoneBand.textContent).toContain('打洞直连');
      expect(phoneBand.textContent).toContain('IPv6');
      expect(phoneBand.textContent).toContain('41 ms');
      expect(phoneBand.textContent).toContain('214 ms');
    });
  });

  it('relay state: shows Relay (never called direct) with violet tint and measured timing', async () => {
    setPageViaBoth('direct');
    installNativeBridge({
      status: { preferred: 'direct', sequence: 1, closure: 0, path: 'relay', path_scope: null, rtt_ms: 85 },
      measure: async () => ({
        basis: 'warm-https-health',
        measuredAt: Date.now(),
        samples: 5,
        current: { kind: 'relay', scope: null, relayRegion: 'hkg1', ok: 5, medianMs: 92, maxMs: 131, error: null },
        tunnel: { kind: 'tunnel', scope: null, relayRegion: null, ok: 5, medianMs: 214, maxMs: 268, error: null },
      }),
    });

    mountDevices('owner');

    const phoneBand = await screen.findByTestId('this-device-route-phone');
    await waitFor(() => {
      expect(phoneBand.textContent).toContain('中继');
      expect(phoneBand.textContent).toContain('92 ms');
      expect(phoneBand.textContent).toContain('214 ms');
    });
    expect(phoneBand.className).toContain('bg-violet-soft/25');
    expect(phoneBand.textContent).not.toContain('直连');
  });

  it('tunnel only state: single Cloudflare tunnel row marked in use, no self-comparison bar, keeps directOn on line 1 without tunnel ms', async () => {
    setPageViaBoth('other');
    installNativeBridge({
      status: { preferred: 'tunnel', sequence: 1, closure: 0, path: null },
      measure: async () => ({
        basis: 'warm-https-health',
        measuredAt: Date.now(),
        samples: 5,
        current: null,
        tunnel: { kind: 'tunnel', scope: null, relayRegion: null, ok: 5, medianMs: 214, maxMs: 268, error: null },
      }),
    });

    mountDevices('owner');

    const phoneBand = await screen.findByTestId('this-device-route-phone');
    await waitFor(() => {
      expect(phoneBand.textContent).toContain('Cloudflare 隧道');
      expect(phoneBand.textContent).toContain('使用中');
      expect(phoneBand.textContent).toContain('214 ms');
    });
    expect(phoneBand.querySelector('.bg-field')).toBeNull();
    expect(document.body.textContent).toContain('连接良好 · 直连已开启');
    expect(document.body.textContent).not.toContain('258 ms');
  });

  it.each([
    ['lan', { path: 'ipv4' as const, path_scope: 'local' as const, rtt_ms: 6 }, 'App 已连上局域网直连 · 6 ms；这个页面还走 Cloudflare 隧道，重开 App 可回到直连。'],
    ['punched', { path: 'ipv6' as const, path_scope: 'global' as const, rtt_ms: 38 }, 'App 已连上打洞直连 · 38 ms；这个页面还走 Cloudflare 隧道，重开 App 可回到直连。'],
    ['relay', { path: 'relay' as const, path_scope: null, rtt_ms: 85 }, 'App 已连上中继 · 85 ms；这个页面还走 Cloudflare 隧道，重开 App 可回到直连。'],
  ])('app-direct-page-tunnel (%s): marks tunnel in use and shows the live App direct note', async (_label, payload, expectedNote) => {
    setPageViaBoth('other');
    installNativeBridge({
      status: { preferred: 'direct', sequence: 2, closure: 0, ...payload },
      measure: async () => ({
        basis: 'warm-https-health',
        measuredAt: Date.now(),
        samples: 5,
        current: null,
        tunnel: { kind: 'tunnel', scope: null, relayRegion: null, ok: 5, medianMs: 214, maxMs: 268, error: null },
      }),
    });

    mountDevices('owner');

    const phoneBand = await screen.findByTestId('this-device-route-phone');
    await waitFor(() => {
      expect(phoneBand.textContent).toContain('Cloudflare 隧道');
      expect(phoneBand.textContent).toContain('使用中');
      expect(phoneBand.textContent).toContain(expectedNote);
    });
  });

  it('app-direct-page-tunnel renders faithful English copy when language is en', async () => {
    await i18n.changeLanguage('en');
    const reach: Reach = { state: 'on', host, account, tunnel: 'up', ms: 258, direct: true };
    render(
      <DevicesPageView
        reach={reach}
        devices={[macbook, iphone]}
        thisDeviceRoute={{
          using: { kind: 'tunnel', relayUp: false },
          appDirect: { kind: 'lan', family: 'ipv4', rttMs: 6 },
        }}
        thisDeviceMeasure={{
          available: true,
          result: {
            measuredAt: Date.now(),
            samples: 5,
            current: null,
            tunnel: { kind: 'tunnel', scope: null, relayRegion: null, ok: 5, medianMs: 214, maxMs: 268, error: null },
          } satisfies DirectMeasurement,
        }}
      />,
    );
    const phoneBand = screen.getByTestId('this-device-route-phone');
    expect(phoneBand.textContent).toContain(
      'The App is already on Direct (local network) · 6 ms; this page is still using the Cloudflare tunnel. Reopen the App to return to direct.',
    );
  });

  it('plain browser: keeps today’s card byte-for-byte with 258 ms and directOn, no route band, no measurement', async () => {
    vi.spyOn(devicesApi, 'devices').mockResolvedValue(snapshot([macbook, chrome]));
    mountDevices('owner');

    expect(await screen.findByText('连接良好 · 258 ms · 直连已开启')).toBeTruthy();
    expect(screen.queryByTestId('this-device-route-phone')).toBeNull();
    expect(screen.queryByTestId('this-device-route-desktop')).toBeNull();
  });

  it('operate-member without ReachCard: renders standalone route band above My devices', () => {
    render(
      <DevicesPageView
        reach={{ state: 'unknown' }}
        viewer="member"
        operate
        devices={[iphone]}
        thisDeviceRoute={{ using: { kind: 'lan', family: 'ipv4', rttMs: 6 } }}
        thisDeviceMeasure={{
          available: true,
          result: {
            measuredAt: Date.now(),
            samples: 5,
            current: { kind: 'ipv4', scope: 'local', relayRegion: null, ok: 5, medianMs: 7, maxMs: 12, error: null },
            tunnel: { kind: 'tunnel', scope: null, relayRegion: null, ok: 5, medianMs: 214, maxMs: 268, error: null },
          },
        }}
      />,
    );

    const phoneBand = screen.getByTestId('this-device-route-phone');
    expect(phoneBand.textContent).toContain('局域网直连');
    expect(phoneBand.textContent).toContain('7 ms');
    expect(phoneBand.textContent).toContain('214 ms');
    expect(phoneBand.className).not.toContain('border-t');
    // ReachCard is absent (no domain/switch).
    expect(screen.queryByText(host)).toBeNull();
  });

  it('measuring state: shows 正在测速… while running and replaces it with timings once finished', async () => {
    setPageViaBoth('direct');
    let resolveMeasure!: (value: RawMeasureAnswer) => void;
    installNativeBridge({
      status: { preferred: 'direct', sequence: 1, closure: 0, path: 'ipv4', path_scope: 'local', rtt_ms: 6 },
      measure: () => new Promise((resolve) => { resolveMeasure = resolve; }),
    });

    mountDevices('owner');

    const phoneBand = await screen.findByTestId('this-device-route-phone');
    await waitFor(() => {
      expect(phoneBand.textContent).toContain('6 ms');
      expect(phoneBand.textContent).toContain('正在测速…');
    });

    await act(async () => {
      resolveMeasure({
        basis: 'warm-https-health',
        measuredAt: Date.now(),
        samples: 5,
        current: { kind: 'ipv4', scope: 'local', relayRegion: null, ok: 5, medianMs: 7, maxMs: 12, error: null },
        tunnel: { kind: 'tunnel', scope: null, relayRegion: null, ok: 5, medianMs: 214, maxMs: 268, error: null },
      });
    });

    await waitFor(() => {
      expect(phoneBand.textContent).not.toContain('正在测速…');
      expect(phoneBand.textContent).toContain('7 ms');
      expect(phoneBand.textContent).toContain('214 ms');
    });
  });

  it('measurement failure: shows unreadable notice and allows manual retry', async () => {
    setPageViaBoth('direct');
    let attempt = 0;
    const { measureSpy } = installNativeBridge({
      status: { preferred: 'direct', sequence: 1, closure: 0, path: 'ipv4', path_scope: 'local', rtt_ms: 6 },
      measure: async () => {
        attempt += 1;
        if (attempt === 1) throw new Error('boom');
        return {
          basis: 'warm-https-health',
          measuredAt: Date.now(),
          samples: 5,
          current: { kind: 'ipv4', scope: 'local', relayRegion: null, ok: 5, medianMs: 8, maxMs: 14, error: null },
          tunnel: { kind: 'tunnel', scope: null, relayRegion: null, ok: 5, medianMs: 205, maxMs: 250, error: null },
        };
      },
    });

    mountDevices('owner');

    const phoneBand = await screen.findByTestId('this-device-route-phone');
    await waitFor(() => {
      expect(within(phoneBand).getByRole('alert').textContent).toContain('这次测速没有结果，可以再测一次。');
    });
    expect(measureSpy).toHaveBeenCalledTimes(1);

    fireEvent.click(within(phoneBand).getByRole('button', { name: '测速' }));
    await waitFor(() => {
      expect(phoneBand.textContent).toContain('8 ms');
      expect(phoneBand.textContent).toContain('205 ms');
      expect(within(phoneBand).queryByRole('alert')).toBeNull();
    });
    expect(measureSpy).toHaveBeenCalledTimes(2);
  });

  it('unmount during measurement: ignores late resolution cleanly', async () => {
    setPageViaBoth('direct');
    let resolveMeasure!: (value: RawMeasureAnswer) => void;
    const { measureSpy } = installNativeBridge({
      status: { preferred: 'direct', sequence: 1, closure: 0, path: 'ipv4', path_scope: 'local', rtt_ms: 6 },
      measure: () => new Promise((resolve) => { resolveMeasure = resolve; }),
    });

    const view = mountDevices('owner');
    await screen.findByTestId('this-device-route-phone');
    await waitFor(() => expect(measureSpy).toHaveBeenCalledTimes(1));

    view.unmount();

    await act(async () => {
      resolveMeasure({
        basis: 'warm-https-health',
        measuredAt: Date.now(),
        samples: 5,
        current: { kind: 'ipv4', scope: 'local', relayRegion: null, ok: 5, medianMs: 7, maxMs: 12, error: null },
        tunnel: { kind: 'tunnel', scope: null, relayRegion: null, ok: 5, medianMs: 214, maxMs: 268, error: null },
      });
    });
    expect(measureSpy).toHaveBeenCalledTimes(1);
  });

  it('no polling and one measurement in flight: fake timers prove exactly one auto-measurement per mount and ↻ guards re-entry', async () => {
    vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval', 'setTimeout', 'clearTimeout', 'Date'], now: Date.UTC(2026, 11, 14, 11, 0, 0) });
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });
    setPageViaBoth('direct');

    let pendingResolve: ((value: RawMeasureAnswer) => void) | null = null;
    let calls = 0;
    const { measureSpy } = installNativeBridge({
      status: { preferred: 'direct', sequence: 1, closure: 0, path: 'ipv4', path_scope: 'local', rtt_ms: 6 },
      measure: () => {
        calls += 1;
        if (calls === 1) {
          return Promise.resolve({
            basis: 'warm-https-health',
            measuredAt: Date.now(),
            samples: 5,
            current: { kind: 'ipv4', scope: 'local', relayRegion: null, ok: 5, medianMs: 7, maxMs: 12, error: null },
            tunnel: { kind: 'tunnel', scope: null, relayRegion: null, ok: 5, medianMs: 214, maxMs: 268, error: null },
          });
        }
        return new Promise((resolve) => { pendingResolve = resolve; });
      },
    });

    mountDevices('owner');
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(measureSpy).toHaveBeenCalledTimes(1);

    // Advance 10 minutes across repeated 5s native path re-reads and 30s page refreshes: NEVER polled.
    for (let i = 0; i < 20; i += 1) {
      await act(async () => {
        await vi.advanceTimersByTimeAsync(30_000);
      });
    }
    expect(measureSpy).toHaveBeenCalledTimes(1);

    // Manual ↻ triggers one new measurement; a second click while in flight is ignored.
    const desktopBand = screen.getByTestId('this-device-route-desktop');
    const phoneBand = screen.getByTestId('this-device-route-phone');
    const desktopRefresh = within(desktopBand).getByRole('button', { name: '测速' });
    const phoneRefresh = within(phoneBand).getByRole('button', { name: '测速' });
    fireEvent.click(desktopRefresh);
    fireEvent.click(phoneRefresh);
    expect(measureSpy).toHaveBeenCalledTimes(2);

    await act(async () => {
      pendingResolve?.({
        basis: 'warm-https-health',
        measuredAt: Date.now(),
        samples: 5,
        current: { kind: 'ipv4', scope: 'local', relayRegion: null, ok: 5, medianMs: 5, maxMs: 9, error: null },
        tunnel: { kind: 'tunnel', scope: null, relayRegion: null, ok: 5, medianMs: 198, maxMs: 240, error: null },
      });
      await Promise.resolve();
    });
    expect(screen.getByTestId('this-device-route-phone').textContent).toContain('5 ms');
  });
});
